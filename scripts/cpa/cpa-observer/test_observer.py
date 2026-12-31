import copy
import datetime as dt
from email.utils import format_datetime
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from observer import (Backend, Observer, QuotaError, Server, Store, now, period_bounds, quota_windows,
                      retry_after_seconds, retry_at_after)


class RetryAfterTests(unittest.TestCase):
    def test_backend_parses_seconds_and_http_date_without_shortening(self):
        backend = Backend('http://127.0.0.1:1', 'synthetic')
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)
        cases = [('172800', 172800, 172800),
                 (format_datetime(future, usegmt=True), 259198, 259201),
                 ('invalid', None, None),
                 ('0', 1, 1)]
        for header, minimum, maximum in cases:
            with self.subTest(header=header), patch.object(backend, 'request', return_value={
                    'status_code': 429, 'body': '{}', 'header': {'Retry-After': [header]}}):
                with self.assertRaises(QuotaError) as error:
                    backend.quota('synthetic')
                actual = error.exception.retry_after
                if minimum is None:
                    self.assertIsNone(actual)
                else:
                    self.assertGreaterEqual(actual, minimum)
                    self.assertLessEqual(actual, maximum)

    def test_extreme_and_multiple_retry_after_values_remain_safe(self):
        self.assertEqual(retry_after_seconds('000000000000000000000'), 1)
        self.assertEqual(retry_after_seconds('9' * 5000), 10**18)
        self.assertEqual(retry_at_after(10**18), dt.datetime.max.replace(tzinfo=dt.timezone.utc).isoformat())
        backend = Backend('http://127.0.0.1:1', 'synthetic')
        with patch.object(backend, 'request', return_value={'status_code': 429, 'body': '{}',
                'header': {'Retry-After': ['120', '172800']}}):
            with self.assertRaises(QuotaError) as error:
                backend.quota('synthetic')
        self.assertEqual(error.exception.retry_after, 172800)


def event(key="test-key-a", execution="execution-a"):
    return {"timestamp": now(), "api_key": key, "execution_id": execution,
            "model": "claude-sonnet-5-5", "provider": "claude", "auth_index": "private-account",
            "source": "private@example.invalid", "failed": False, "latency_ms": 20,
            "tokens": {"input_tokens": 100, "output_tokens": 30, "total_tokens": 130},
            "token_breakdown": {"schema_version": 2, "quality": "complete", "total_tokens": 130,
                                "input": {"total_tokens": 100, "uncached_tokens": 60,
                                          "cache_read_tokens": 30, "cache_write_tokens": 10},
                                "output": {"total_tokens": 30, "reasoning_tokens": 20},
                                "unclassified_tokens": 0}}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "usage.sqlite"
        self.prices = json.loads(Path(__file__).with_name("prices.json").read_text())
        self.store = Store(self.path, "test-secret", {}, self.prices)

    def tearDown(self):
        self.temp.cleanup()

    def test_dedup_cache_and_cost_bounds(self):
        self.assertEqual(self.store.ingest([event(), event()]), (1, 0))
        totals = self.store.summary(self.store.client("test-key-a"), "all")["totals"]
        self.assertEqual(totals["total_tokens"], 130)
        self.assertEqual(totals["uncached_tokens"], 60)
        self.assertEqual(totals["output_tokens"], 30)  # Thinking is already included.
        self.assertAlmostEqual(totals["estimated_cost_usd_low"], (60*2 + 30*.1 + 10*2.5 + 30*10)/1e6)
        self.assertGreater(totals["estimated_cost_usd_high"], totals["estimated_cost_usd_low"])

    def test_actual_cache_ttl_is_stored_and_priced(self):
        for index, (five, hour) in enumerate(((10, 0), (0, 10), (3, 7))):
            item = event(execution=f"ttl-{index}")
            item['tokens']['cache_creation'] = {
                'ephemeral_5m_input_tokens': five, 'ephemeral_1h_input_tokens': hour}
            self.assertEqual(self.store.ingest([item, item]), (1, 0))
        report = self.store.summary(self.store.client('test-key-a'), 'all')
        totals = report['totals']
        self.assertEqual((totals['cache_write_5m_tokens'], totals['cache_write_1h_tokens']), (13, 17))
        expected = (3 * (60*2 + 30*.1 + 30*10) + 13*2.5 + 17*4) / 1e6
        self.assertAlmostEqual(totals['estimated_cost_usd'], expected)
        self.assertEqual(totals['estimated_cost_usd_low'], totals['estimated_cost_usd_high'])
        self.assertEqual(totals['cache_ttl_unknown_requests'], 0)
        self.assertTrue(all(row['cache_write_5m_tokens'] is not None for row in report['recent']))
        overview = self.store.overview(self.store.client('test-key-a'))
        self.assertEqual(overview['windows'][-1]['totals'], totals)

    def test_missing_or_invalid_ttl_is_not_invented(self):
        for index, creation in enumerate((None, 'invalid', {},
                {'ephemeral_5m_input_tokens': 3, 'ephemeral_1h_input_tokens': 8},
                {'ephemeral_5m_input_tokens': True, 'ephemeral_1h_input_tokens': 9},
                {'ephemeral_5m_input_tokens': -1, 'ephemeral_1h_input_tokens': 11})):
            item = event(execution=f"unknown-ttl-{index}")
            item['tokens']['cache_creation'] = creation
            self.assertEqual(self.store.ingest([item]), (1, 0))
        totals = self.store.summary(self.store.client('test-key-a'), 'all')['totals']
        self.assertEqual(totals['cache_ttl_unknown_requests'], 6)
        self.assertIsNone(totals['cache_write_1h_tokens'])
        self.assertIsNone(totals['cache_write_5m_tokens'])
        self.assertEqual(totals['estimated_cost_usd'], totals['estimated_cost_usd_high'])

    def test_811_native_queue_ttl_is_stored_and_priced(self):
        for index, (fields, expected) in enumerate((
            ({"cache_creation_5m_tokens": 10}, (10, 0)),
            ({"cache_creation_1h_tokens": 10}, (0, 10)),
            ({"cache_creation_5m_tokens": 3, "cache_creation_1h_tokens": 7}, (3, 7)),
        )):
            item = event(execution=f"native-ttl-{index}")
            item["tokens"].update(fields)
            self.assertEqual(self.store.ingest([item, item]), (1, 0))
            with self.store.db() as con:
                self.assertEqual(tuple(con.execute("SELECT cache_write_5m_tokens, cache_write_1h_tokens "
                                                   "FROM cache_ttl ORDER BY rowid DESC LIMIT 1").fetchone()), expected)
        totals = self.store.summary(self.store.client("test-key-a"), "all")["totals"]
        self.assertEqual((totals["cache_write_5m_tokens"], totals["cache_write_1h_tokens"]), (13, 17))
        self.assertAlmostEqual(totals["estimated_cost_usd"], (3 * (60*2 + 30*.1 + 30*10) + 13*2.5 + 17*4) / 1e6)
        self.assertEqual(totals["cache_ttl_unknown_requests"], 0)

    def test_native_queue_split_rejects_mismatches_and_unpriced_windows(self):
        for index, fields in enumerate((
            {"cache_creation_5m_tokens": 8},
            {"cache_creation_5m_tokens": True, "cache_creation_1h_tokens": 10},
            {"cache_creation_5m_tokens": 8, "cache_creation_30m_tokens": 2},
            {"cache_creation_1h_tokens": 10, "cache_creation_12h_tokens": 1},
        )):
            item = event(execution=f"native-invalid-{index}")
            item["tokens"].update(fields)
            self.assertEqual(self.store.ingest([item]), (1, 0))
        totals = self.store.summary(self.store.client("test-key-a"), "all")["totals"]
        self.assertEqual(totals["cache_ttl_unknown_requests"], 4)
        self.assertIsNone(totals["cache_write_5m_tokens"])
        self.assertIsNone(totals["cache_write_1h_tokens"])

    def test_old_database_migrates_without_repricing_or_losing_history(self):
        self.store.ingest([event()])
        before = self.store.summary(self.store.client('test-key-a'), 'all')
        with self.store.db() as con:
            self.assertEqual(len(list(con.execute('PRAGMA table_info(records)'))), 19)
            con.execute('DROP TABLE cache_ttl')
        for _ in range(2):
            self.store = Store(self.path, 'test-secret', {}, self.prices)
        after = self.store.summary(self.store.client('test-key-a'), 'all')
        self.assertEqual(before['totals'], after['totals'])
        self.assertEqual(before['recent'], after['recent'])
        self.assertEqual(self.store.ingest([event()]), (0, 0))
        self.assertIsNone(after['recent'][0]['cache_write_5m_tokens'])

    def test_legacy_writer_keeps_working_after_upgrade(self):
        # A rolled-back observer still writes the original 19-column record.
        with self.store.db() as con:
            row = self.store.normalize(event())[:19]
            con.execute('INSERT INTO records VALUES (' + ','.join('?' * 19) + ')', row)
        report = self.store.summary(self.store.client('test-key-a'), 'all')
        self.assertEqual(report['totals']['requests'], 1)
        self.assertEqual(report['totals']['cache_ttl_unknown_requests'], 1)

    def test_per_key_isolation_and_storage_contains_no_secrets(self):
        self.store.ingest([event(), event("test-key-b", "execution-b")])
        a = self.store.summary(self.store.client("test-key-a"), "all")
        self.assertEqual(a["totals"]["requests"], 1)
        with self.store.db() as con:
            rows = json.dumps([tuple(r) for r in con.execute("SELECT * FROM records")])
        for secret in ["test-key-a", "test-key-b", "private-account", "private@example.invalid"]:
            self.assertNotIn(secret, rows)

    def test_unknown_accounting_is_not_reported_as_zero(self):
        item = event()
        item.pop("token_breakdown")
        self.store.ingest([item])
        totals = self.store.summary(self.store.client("test-key-a"), "all")["totals"]
        self.assertIsNone(totals["cache_read_tokens"])
        self.assertIsNone(totals["estimated_cost_usd_low"])
        self.assertEqual(totals["incomplete_accounting_requests"], 1)

    def test_bad_breakdown_cannot_be_priced(self):
        item = event()
        item["token_breakdown"]["input"]["uncached_tokens"] = 999
        self.store.ingest([item])
        self.assertIsNone(self.store.summary(self.store.client("test-key-a"), "all")["totals"]["estimated_cost_usd_low"])

    def test_beijing_day_boundary(self):
        start, end = period_bounds("day", "2026-10-25")
        self.assertTrue(start.startswith("2026-10-24T16:00:00"))
        self.assertTrue(end.startswith("2026-10-25T16:00:00"))
        with self.assertRaises(ValueError):
            period_bounds("month", "2026-13")

    def test_account_and_recent_filters_preserve_unknowns(self):
        before, after = event(execution="before"), event(execution="after")
        before.update(timestamp="2026-10-25T15:59:59Z", auth_index=None)
        before.pop("token_breakdown")
        after.update(timestamp="2026-10-25T16:00:00Z")
        self.store.ingest([before, after])
        report = self.store.summary(self.store.client("test-key-a"), "day", "2026-10-25")
        self.assertEqual(report["totals"]["requests"], 1)
        self.assertEqual(len(report["recent"]), 1)
        self.assertIsNone(report["accounts"][0]["id"])
        self.assertIsNone(report["recent"][0]["account_id"])
        self.assertIsNone(report["accounts"][0]["cache_read_tokens"])
        self.assertIsNone(report["recent"][0]["estimated_cost_usd_low"])

    def test_overview_rolling_boundaries_isolation_and_unknowns(self):
        cutoff = dt.datetime(2026, 10, 25, 12, tzinfo=dt.timezone.utc)
        offsets = [1800, 3600, 3601, 7*86400, 7*86400+1, 30*86400, 30*86400+1, 0, -1]
        items = []
        for index, seconds in enumerate(offsets):
            item = event(execution=f"window-{index}")
            item["timestamp"] = (cutoff - dt.timedelta(seconds=seconds)).isoformat()
            if index == 6:
                item.pop("token_breakdown")
            items.append(item)
        other = event("test-key-b", "other-window")
        other["timestamp"] = items[0]["timestamp"]
        self.store.ingest(items + [other])

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cutoff

        with patch("observer.dt.datetime", Clock):
            result = self.store.overview(self.store.client("test-key-a"))
        self.assertEqual([w["period"] for w in result["windows"]], ["1h", "7d", "30d", "all"])
        self.assertEqual([w["totals"]["requests"] for w in result["windows"]], [2, 4, 6, 7])
        self.assertEqual([w["totals"]["total_tokens"] for w in result["windows"]], [260, 520, 780, 910])
        self.assertEqual({w["end_utc"] for w in result["windows"]}, {result["as_of"]})
        self.assertIsNone(result["windows"][-1]["totals"]["cache_read_tokens"])
        self.assertEqual(result["windows"][-1]["totals"]["priced_requests"], 6)
        self.assertNotIn("test-key", json.dumps(result))
        self.assertNotIn("private-account", json.dumps(result))

    def test_empty_overview_and_rolling_date_validation(self):
        result = self.store.overview(self.store.client("test-key-a"))
        self.assertEqual([w["totals"]["requests"] for w in result["windows"]], [0]*4)
        self.assertTrue(all(w["totals"]["estimated_cost_usd_low"] is None for w in result["windows"]))
        self.assertEqual([w["models"] for w in result["windows"]], [[]]*4)
        for period, seconds in (("1h", 3600), ("7d", 604800), ("30d", 2592000)):
            start, end = period_bounds(period)
            self.assertEqual((dt.datetime.fromisoformat(end)-dt.datetime.fromisoformat(start)).total_seconds(), seconds)
            with self.assertRaises(ValueError):
                period_bounds(period, "2026-10-25")

    def test_overview_model_costs_unknowns_and_frozen_prices(self):
        large = event(execution="large")
        large["token_breakdown"]["input"] = {
            "total_tokens": 900, "uncached_tokens": 0, "cache_read_tokens": 900, "cache_write_tokens": 0}
        large["token_breakdown"]["total_tokens"] = 930
        unknown = event(execution="unpriced")
        unknown["model"] = "unlisted-model"
        other = event("test-key-b", "other")
        other["model"] = "other-key-only-model"
        self.store.ingest([event(), large, unknown, other])
        client = self.store.client("test-key-a")
        result = self.store.overview(client)
        self.assertNotIn("other-key-only-model", json.dumps(result))
        for window in result["windows"]:
            rows = {row["model"]: row for row in window["models"]}
            self.assertEqual(set(rows), {"claude-sonnet-5-5", "unlisted-model"})
            known = rows["claude-sonnet-5-5"]
            self.assertEqual((known["input_tokens"], known["cache_read_tokens"]), (1000, 930))
            self.assertEqual(window["totals"]["requests"], sum(r["requests"] for r in rows.values()))
            self.assertEqual(window["totals"]["priced_requests"], 2)
            self.assertIsNone(rows["unlisted-model"]["estimated_cost_usd_low"])
            self.assertAlmostEqual(window["totals"]["estimated_cost_usd_low"], (448 + 390)/1e6)
            self.assertAlmostEqual(known["estimated_cost_usd_high"], (463 + 390)/1e6)
        self.store.prices["models"]["claude-sonnet-5-5"]["input"] = 9999
        frozen = self.store.overview(client)
        self.assertEqual(result["windows"][-1]["totals"], frozen["windows"][-1]["totals"])
        legacy = event(execution="legacy")
        legacy.pop("token_breakdown")
        self.store.ingest([legacy])
        window = self.store.overview(client)["windows"][-1]
        known = next(r for r in window["models"] if r["model"] == "claude-sonnet-5-5")
        self.assertIsNone(known["cache_read_tokens"])
        self.assertIsNone(window["totals"]["cache_read_tokens"])
        self.assertEqual((known["priced_requests"], known["requests"]), (2, 3))
        self.assertEqual((window["totals"]["priced_requests"], window["totals"]["requests"]), (2, 4))


class FakeBackend:
    def __init__(self):
        self.keys = {"test-key-a", "test-key-b"}
        self.fail_quota = False

    def valid_key(self, key):
        return key in self.keys

    def accounts(self):
        return [{"name": "synthetic.json", "auth_index": "private-index", "provider": "claude", "disabled": False}]

    def quota(self, _):
        if self.fail_quota:
            raise ValueError("permission denied")
        return {"five_hour": {"utilization": 25, "resets_at": "2026-10-26T00:00:00Z"},
                "seven_day": {"utilization": 90, "resets_at": None}}


class APITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        config = {"hmac_secret": "test-secret", "management_key": "test-manager",
                  "database": str(Path(self.temp.name) / "usage.sqlite"), "cpa_base_url": "http://127.0.0.1:8317",
                  "prices_file": str(Path(__file__).with_name("prices.json"))}
        self.observer = Observer(config)
        self.observer.backend = FakeBackend()
        self.observer.store.ingest([event(), event("test-key-b", "execution-b")])
        self.observer.refresh_quota()
        self.server = Server(("127.0.0.1", 0), self.observer)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:" + str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def get(self, path, key=None):
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            with urlopen(Request(self.base + path, headers=headers), timeout=3) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def test_auth_and_no_other_client_selector(self):
        self.assertEqual(self.get("/v1/quota")[0], 401)
        self.assertEqual(self.get("/v1/quota", "invalid")[0], 401)
        self.assertEqual(self.get("/v1/usage?client=other", "test-key-a")[0], 400)
        self.assertEqual(self.get("/v1/quota?account=other", "test-key-a")[0], 400)
        status, body = self.get("/v1/usage?period=all", "test-key-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["totals"]["requests"], 1)

    def test_quota_is_shared_and_contains_no_credentials(self):
        status, body = self.get("/v1/quota", "test-key-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "shared_pool")
        self.assertEqual(body["windows"]["five_hour"]["remaining_percent"], 75)
        self.assertNotIn("private-index", json.dumps(body))

    def test_own_usage_account_ids_match_quota_without_leaking_other_keys(self):
        extra = event(execution="newer-a")
        extra.update(auth_index="private-index", timestamp="2099-01-01T00:00:00Z")
        self.observer.store.ingest([extra])
        status, body = self.get("/v1/usage?period=all&recent=1", "test-key-a")
        quota_id = self.observer.quota_response()["accounts"][0]["id"]
        self.assertEqual(status, 200)
        self.assertEqual(body["totals"]["requests"], 2)
        self.assertEqual(sum(a["requests"] for a in body["accounts"]), 2)
        self.assertEqual(len(body["recent"]), 1)
        self.assertEqual(body["recent"][0]["account_id"], quota_id)
        self.assertEqual(body["recent"][0]["total_tokens"], 130)
        self.assertIn(quota_id, {a["id"] for a in body["accounts"]})
        other = self.get("/v1/usage?period=all&recent=50", "test-key-b")[1]
        self.assertEqual(other["totals"]["requests"], 1)
        self.assertEqual(len(other["recent"]), 1)
        self.assertNotEqual(other["recent"][0]["account_id"], quota_id)
        for private in ("test-key-a", "test-key-b", "private-index", "private@example.invalid", "execution-a"):
            self.assertNotIn(private, json.dumps(body))

    def test_recent_limits_cannot_expand_client_scope(self):
        body = self.get("/v1/usage?period=all&recent=0", "test-key-a")[1]
        self.assertEqual(body["recent"], [])
        self.assertEqual(body["totals"]["requests"], 1)
        for query in ("recent=51", "recent=-1", "recent=", "recent=1&recent=2", "account=other", "client=other"):
            self.assertEqual(self.get("/v1/usage?" + query, "test-key-a")[0], 400)

    def test_overview_api_and_rolling_details_are_own_key_only(self):
        status, body = self.get("/v1/usage?period=overview", "test-key-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "own_key")
        self.assertEqual([w["totals"]["requests"] for w in body["windows"]], [1]*4)
        self.assertEqual([w["models"][0]["requests"] for w in body["windows"]], [1]*4)
        self.assertTrue(all(w["models"][0]["model"] == "claude-sonnet-5-5" for w in body["windows"]))
        self.assertNotIn("recent", body)
        for query in ("period=overview&date=2026-10", "period=overview&recent=0",
                      "period=overview&client=other", "period=overview&period=all"):
            self.assertEqual(self.get("/v1/usage?" + query, "test-key-a")[0], 400)
        for period in ("1h", "7d", "30d"):
            status, body = self.get("/v1/usage?period=" + period, "test-key-a")
            self.assertEqual(status, 200)
            self.assertEqual(body["totals"]["requests"], 1)

    def test_revoke_takes_effect_after_short_cache(self):
        self.assertEqual(self.get("/v1/quota", "test-key-a")[0], 200)
        self.observer.backend.keys.remove("test-key-a")
        with self.observer.lock:
            self.observer.auth_cache.clear()  # Simulate expiry of the five-second cache.
        self.assertEqual(self.get("/v1/quota", "test-key-a")[0], 401)

    def test_failed_quota_stays_stale_not_full(self):
        self.observer.backend.fail_quota = True
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertTrue(body["stale"])
        self.assertEqual(body["accounts_with_fresh_quota"], 0)
        self.assertIsNone(body["windows"]["five_hour"]["remaining_percent"])

    def test_unknown_reported_model_window_does_not_break_aggregate(self):
        self.observer.backend.quota = lambda _: {'five_hour': {'utilization': 25},
            'seven_day': {'utilization': 30}, 'seven_day_opus': {'utilization': None}}
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertIsNone(body['accounts'][0]['windows']['seven_day_opus']['remaining_percent'])
        self.assertEqual(body['windows']['seven_day_opus']['known_accounts'], 0)
        self.assertIsNone(body['windows']['seven_day_opus']['min_remaining_percent'])
        stored = json.loads(self.observer.store.meta('quota_snapshot'))['accounts'][0]
        self.assertNotIn('seven_day_opus', stored['windows'])
        self.assertIn('seven_day_opus', stored['unknown_windows'])

    def test_unknown_and_huge_windows_remain_unknown_without_a_prior_sample(self):
        self.observer.store.meta("quota_snapshot", "{}")
        self.observer.backend.quota = lambda _: {'seven_day': None}
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertIsNone(body['accounts'][0]['windows']['seven_day']['remaining_percent'])
        self.assertEqual(body['accounts_with_fresh_quota'], 0)
        self.observer.backend.quota = lambda _: {'five_hour': {'utilization': 20},
                                                 'seven_day_opus': {'utilization': 10**400}}
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertEqual(body['accounts'][0]['windows']['five_hour']['remaining_percent'], 80)
        self.assertIsNone(body['accounts'][0]['windows']['seven_day_opus']['remaining_percent'])

    def test_multiple_accounts_do_not_add_percentages(self):
        data = json.loads(self.observer.store.meta("quota_snapshot"))
        data["accounts"].append(copy.deepcopy(data["accounts"][0]))
        data["accounts"][1]["id"] = "account-2"
        self.observer.store.meta("quota_snapshot", json.dumps(data))
        window = self.observer.quota_response()["windows"]["five_hour"]
        self.assertIsNone(window["remaining_percent"])
        self.assertEqual(window["min_remaining_percent"], 75)
        self.assertEqual(window["max_remaining_percent"], 75)

    def paired_backend(self):
        backend = FakeBackend()
        backend.calls = []
        backend.refreshes = []
        backend.accounts = lambda: [
            {"name": "main.json", "auth_index": "model-index", "provider": "claude", "disabled": False},
            {"name": "quota.json", "auth_index": "quota-index", "provider": "claude", "disabled": True,
             "email": "owner@example.invalid"}]
        original = backend.quota
        def quota(index):
            backend.calls.append(index)
            return original(index)
        backend.quota = quota
        backend.refresh_credential = backend.refreshes.append
        self.observer.config["quota_bindings"] = {
            "main.json": {"credential": "quota.json", "expected_email": "owner@example.invalid"}}
        self.observer.backend = backend
        return backend

    def test_paired_quota_credential_is_not_a_second_pool_account(self):
        backend = self.paired_backend()
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertEqual(backend.calls, ["quota-index"])
        self.assertEqual(body["accounts_total"], 1)
        self.assertEqual(body["accounts_enabled"], 1)
        self.assertEqual(body["accounts_with_fresh_quota"], 1)
        for private in ("main.json", "quota.json", "owner@example.invalid", "quota-index", "source_revision",
                        "display_principals"):
            self.assertNotIn(private, json.dumps(body))

    def test_quota_authorization_and_rate_limit_are_independent_for_shared_and_paired_sources(self):
        backend = self.paired_backend()
        paired, helper = backend.accounts()
        shared = dict(paired, name="shared.json", auth_index="shared-index")
        healthy = dict(paired, name="healthy.json", auth_index="healthy-index")
        backend.accounts = lambda: [shared, healthy, paired, helper]
        self.observer.refresh_quota()
        fresh = self.observer.quota_response()["accounts"]

        original = backend.quota
        def quota(index):
            if index in {"shared-index", "quota-index"}:
                backend.calls.append(index)
                raise QuotaError("upstream_http_429", 429, 3600)
            return original(index)
        backend.quota = quota
        self.observer.refresh_quota()
        limited = self.observer.quota_response()["accounts"]

        shared["status_message"] = "OAuth: INVALID_GRANT: private provider diagnostic"
        helper["requires_sign_in"] = True
        backend.calls.clear()
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, ["healthy-index"])
        self.assertEqual(backend.refreshes, [])
        code, public = self.get("/v1/quota", "test-key-a")
        self.assertEqual(code, 200)
        self.assertEqual(public["accounts_total"], 3)
        self.assertEqual(public["accounts_with_fresh_quota"], 1)
        accounts = public["accounts"]
        for index in (0, 2):
            self.assertEqual(accounts[index]["quota_auth_status"], "reauthorize")
            self.assertEqual(accounts[index]["reason"], "upstream_http_429")
            self.assertTrue(accounts[index]["stale"])
            self.assertEqual(accounts[index]["windows"], fresh[index]["windows"])
            self.assertEqual(accounts[index]["as_of"], fresh[index]["as_of"])
            self.assertEqual(accounts[index]["retry_at"], limited[index]["retry_at"])
        self.assertNotIn("quota_auth_status", accounts[1])
        self.assertNotIn("reason", accounts[1])
        for private in ("private provider diagnostic", "quota.json", "quota-index", "owner@example.invalid"):
            self.assertNotIn(private, json.dumps(public))

        shared.pop("status_message")
        helper["requires_sign_in"] = False
        paired["status_message"] = "invalid grant (forwarding credential only)"
        calls = len(backend.calls)
        self.observer.refresh_quota(scheduled=True)
        self.assertEqual(len(backend.calls), calls)
        for index in (0, 2):
            recovered = self.observer.quota_response()["accounts"][index]
            self.assertNotIn("quota_auth_status", recovered)
            for field in ("windows", "as_of", "reason", "retry_at"):
                self.assertEqual(recovered[field], accounts[index][field])

    def test_helper_stays_suspended_past_429_until_inventory_recovers(self):
        backend = self.paired_backend()
        main, helper = backend.accounts()
        inventory_reads = []
        def accounts():
            inventory_reads.append(True)
            return [main, helper]
        backend.accounts = accounts
        self.observer.refresh_quota()
        fresh = self.observer.quota_response()["accounts"][0]
        original = backend.quota

        def limited(index):
            backend.calls.append(index)
            raise QuotaError("upstream_http_429", 429, 3600)

        backend.quota = limited
        self.observer.refresh_quota()
        deadline = self.observer.quota_response()["accounts"][0]["retry_at"]
        helper.update(refresh_error={"code": "invalid_grant", "message": "private provider diagnostic"}, updated_at="broken")
        restarted = Observer(self.observer.config)
        restarted.backend = backend
        backend.calls.clear()
        inventory_reads.clear()
        restarted.refresh_quota(scheduled=True)
        active = restarted.quota_response()["accounts"][0]
        self.assertEqual(active["quota_auth_status"], "reauthorize")
        self.assertEqual(active["reason"], "upstream_http_429")
        self.assertEqual(active["retry_at"], deadline)

        expired = "2000-01-01T00:00:00+00:00"
        snapshot = json.loads(restarted.store.meta("quota_snapshot"))
        snapshot["accounts"][0]["retry_at"] = expired
        restarted.store.meta("quota_snapshot", json.dumps(snapshot))
        restarted.store.meta("quota_backoff:" + restarted.store.digest("quota-source:quota-index"), expired)
        elapsed = restarted.quota_response()["accounts"][0]
        self.assertEqual(elapsed["reason"], "quota_reauthorization_required")
        self.assertNotIn("retry_at", elapsed)
        restarted.refresh_quota(scheduled=True)
        restarted.quota_last_attempt = 0
        manual = restarted.quota_control({"action": "refresh"})
        self.assertEqual(manual["status"], "unavailable")
        paused = manual["snapshot"]["accounts"][0]
        self.assertEqual(paused["reason"], "quota_reauthorization_required")
        self.assertEqual(paused["quota_auth_status"], "reauthorize")
        self.assertEqual(paused["windows"], fresh["windows"])
        self.assertEqual(paused["as_of"], fresh["as_of"])
        self.assertTrue(paused["stale"])
        self.assertTrue(paused["enabled"])
        self.assertNotIn("retry_at", paused)
        self.assertNotIn("next_poll_at", paused)
        self.assertNotIn("private provider diagnostic", json.dumps(manual))
        self.assertEqual(len(inventory_reads), 3)
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.refreshes, [])

        helper.pop("refresh_error")
        backend.quota = original
        restarted.refresh_quota(scheduled=True)
        resumed = restarted.quota_response()["accounts"][0]
        self.assertFalse(resumed["stale"])
        self.assertNotIn("quota_auth_status", resumed)
        self.assertGreater(resumed["as_of"], fresh["as_of"])
        self.assertEqual(backend.calls, ["quota-index"])
        self.assertEqual(len(inventory_reads), 4)
        self.assertTrue(helper["disabled"])

    def test_redemption_checks_current_helper_authorization_before_upstream_requests(self):
        backend = self.paired_backend()
        main, helper = backend.accounts()
        backend.accounts = lambda: [main, helper]
        self.observer.refresh_quota()
        account = self.observer.quota_response()["accounts"][0]["id"]
        helper["status_message"] = "OAuth: invalid grant (test diagnostic)"
        backend.calls.clear()
        self.assertNotIn("quota_auth_status", self.observer.quota_response()["accounts"][0])
        with patch.object(backend, "request", create=True) as upstream:
            with self.assertRaisesRegex(QuotaError, "quota_reauthorization_required"):
                self.observer.quota_control({"action": "redeem", "account_id": account, "grant_id": "test-grant",
                                             "operation_id": "test-operation"})
            upstream.assert_not_called()
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.refreshes, [])
        self.assertFalse(self.observer.quota_response(admin=True)["accounts"][0]["reset_pending"])

    def test_quota_rebinding_does_not_expose_diagnosis_of_the_old_source(self):
        backend = self.paired_backend()
        main, helper = backend.accounts()
        backend.accounts = lambda: [main, helper]
        self.observer.refresh_quota()
        helper["requires_sign_in"] = True
        backend.calls.clear()
        self.observer.refresh_quota(scheduled=True)
        self.assertEqual(backend.calls, [])
        old = self.observer.quota_response()["accounts"][0]
        self.assertEqual(old["quota_auth_status"], "reauthorize")
        self.assertTrue(old["windows"])
        self.observer.store.quota_backoff("quota-index", retry_at_after(3600))
        self.assertIn("retry_at", self.observer.quota_response()["accounts"][0])
        self.observer.config["quota_bindings"]["main.json"]["credential"] = "other.json"
        rebound = self.observer.quota_response()["accounts"][0]
        self.assertNotIn("quota_auth_status", rebound)
        self.assertNotIn("retry_at", rebound)
        self.assertEqual(rebound["reason"], "quota_source_unverified")
        self.assertEqual(rebound["windows"], {})
        self.assertIsNone(rebound["as_of"])

    def test_wrong_quota_identity_never_queries_or_reuses_other_account_data(self):
        backend = self.paired_backend()
        self.observer.refresh_quota()
        self.observer.config["quota_bindings"]["main.json"]["expected_email"] = "other@example.invalid"
        backend.calls.clear()
        self.observer.refresh_quota()
        body = self.observer.quota_response()
        self.assertEqual(backend.calls, [])
        self.assertEqual(body["accounts"][0]["reason"], "quota_identity_mismatch")
        self.assertEqual(body["accounts"][0]["windows"], {})
        self.assertEqual(body["accounts_with_fresh_quota"], 0)

    def test_expired_quota_source_refreshes_once_without_enabling_it(self):
        backend = self.paired_backend()
        main, helper = backend.accounts()
        backend.accounts = lambda: [main, helper]
        original = FakeBackend().quota
        def quota(index):
            backend.calls.append(index)
            if len(backend.calls) == 1:
                raise QuotaError("upstream_http_401", 401)
            return original(index)
        backend.quota = quota
        self.observer.refresh_quota()
        self.assertEqual(backend.refreshes, ["quota.json"])
        self.assertEqual(backend.calls, ["quota-index", "quota-index"])
        self.assertEqual(self.observer.quota_response()["accounts_with_fresh_quota"], 1)
        self.assertNotIn("quota_auth_status", self.observer.quota_response()["accounts"][0])
        self.assertTrue(backend.accounts()[1]["disabled"])

    def test_scope_failure_does_not_trigger_refresh_and_rate_limit_backs_off(self):
        backend = self.paired_backend()
        def quota(index):
            backend.calls.append(index)
            raise QuotaError("missing_scope", 403)
        backend.quota = quota
        self.observer.refresh_quota()
        self.assertEqual(backend.refreshes, [])
        self.assertEqual(self.observer.quota_response()["accounts"][0]["reason"], "missing_scope")
        def limited(index):
            backend.calls.append(index)
            raise QuotaError("upstream_http_429", 429, 3600)
        backend.quota = limited
        self.observer.refresh_quota()
        before = len(backend.calls)
        self.observer.refresh_quota()
        self.assertEqual(len(backend.calls), before)
        self.assertIn("retry_at", self.observer.quota_response()["accounts"][0])

    def test_401_with_retry_after_does_not_refresh_and_requery_early(self):
        backend = self.paired_backend()
        def limited(index):
            backend.calls.append(index)
            raise QuotaError('upstream_http_401', 401, 3600)
        backend.quota = limited
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, ['quota-index'])
        self.assertEqual(backend.refreshes, [])
        self.assertIsNotNone(self.observer.store.quota_backoff('quota-index'))

    def test_retry_after_from_backend_persists_full_delay_and_survives_restart(self):
        backend = self.paired_backend()
        transport = Backend('http://127.0.0.1:1', 'synthetic')
        def quota(index):
            backend.calls.append(index)
            return transport.quota(index)
        backend.quota = quota
        for header, minimum in [('172800', 172795), ('9' * 5000, 30000000000)]:
            data = json.loads(self.observer.store.meta('quota_snapshot'))
            data['accounts'][0].pop('retry_at', None)
            self.observer.store.meta('quota_snapshot', json.dumps(data))
            key = 'quota_backoff:' + self.observer.store.digest('quota-source:quota-index')
            self.observer.store.meta(key, '2000-01-01T00:00:00+00:00')
            with self.subTest(header=header[:8]), patch.object(transport, 'request', return_value={
                    'status_code': 429, 'body': '{}', 'header': {'Retry-After': [header]}}):
                self.observer.refresh_quota()
                item = self.observer.quota_response(admin=True)['accounts'][0]
                delay = (dt.datetime.fromisoformat(item['retry_at']) - dt.datetime.now(dt.timezone.utc)).total_seconds()
                self.assertGreaterEqual(delay, minimum)
                before = len(backend.calls)
                restarted = Observer(self.observer.config)
                restarted.backend = backend
                restarted.refresh_quota()
                self.assertEqual(len(backend.calls), before)

    def test_rate_limit_preserves_grants_and_persists_adaptive_backoff(self):
        backend = self.paired_backend()
        original = backend.quota
        backend.quota = lambda index: dict(original(index), cedar_ember={"eligible": True, "grants": [{
            "id": "test-grant", "resets_total": 1, "resets_left": 1}]})
        self.observer.refresh_quota()
        fresh = self.observer.quota_response(admin=True)["accounts"][0]
        def limited(index):
            backend.calls.append(index)
            raise QuotaError("upstream_http_429", 429, 1)
        backend.quota = limited
        self.observer.refresh_quota()
        failed = self.observer.quota_response(admin=True)["accounts"][0]
        self.assertTrue(failed["stale"])
        self.assertEqual(failed["resets"], fresh["resets"])
        self.assertEqual(failed["poll_interval_seconds"], 120)
        self.assertGreater((dt.datetime.fromisoformat(failed["retry_at"]) - dt.datetime.now(dt.timezone.utc)).total_seconds(), 115)
        self.assertEqual(self.observer.quota_response()["query_status"], "unavailable")
        self.assertNotIn("resets", self.observer.quota_response()["accounts"][0])
        before = len(backend.calls)
        restarted = Observer(self.observer.config)
        restarted.backend = backend
        restarted.refresh_quota()
        self.assertEqual(len(backend.calls), before)
        self.assertEqual(restarted.quota_response(admin=True)["accounts"][0]["resets"], fresh["resets"])
        data = json.loads(restarted.store.meta("quota_snapshot"))
        data["accounts"][0]["retry_at"] = "2000-01-01T00:00:00+00:00"
        restarted.store.meta("quota_snapshot", json.dumps(data))
        key = 'quota_backoff:' + restarted.store.digest('quota-source:quota-index')
        restarted.store.meta(key, '2000-01-01T00:00:00+00:00')
        restarted.refresh_quota()
        self.assertEqual(restarted.quota_response()["accounts"][0]["poll_interval_seconds"], 240)
        data = json.loads(restarted.store.meta("quota_snapshot"))
        data["accounts"][0]["retry_at"] = "2000-01-01T00:00:00+00:00"
        restarted.store.meta("quota_snapshot", json.dumps(data))
        restarted.store.meta(key, '2000-01-01T00:00:00+00:00')
        backend.quota = original
        restarted.refresh_quota()
        self.assertFalse(restarted.quota_response()["stale"])
        before = len(backend.calls)
        restarted.refresh_quota(scheduled=True)
        self.assertEqual(len(backend.calls), before)

    def test_revised_source_keeps_schedule_and_displays_same_principal_quota_as_stale(self):
        backend = self.paired_backend()
        original_accounts, original_quota = backend.accounts, backend.quota
        revision = "first"

        def accounts():
            entries = original_accounts()
            entries[1]["updated_at"] = revision
            return entries

        def limited(index):
            backend.calls.append(index)
            raise QuotaError("upstream_http_429", 429, 1)

        def expire_backoff(observer):
            data = json.loads(observer.store.meta("quota_snapshot"))
            expired = "2000-01-01T00:00:00+00:00"
            data["accounts"][0]["retry_at"] = expired
            observer.store.meta("quota_snapshot", json.dumps(data))
            key = 'quota_backoff:' + observer.store.digest('quota-source:quota-index')
            observer.store.meta(key, expired)

        backend.accounts = accounts
        self.observer.refresh_quota()
        first = self.observer.quota_response()["accounts"][0]
        backend.quota = limited
        self.observer.refresh_quota()
        limited_before = self.observer.quota_response(admin=True)["accounts"][0]
        revision = "second"
        restarted = Observer(self.observer.config)
        restarted.backend = backend
        before = len(backend.calls)
        restarted.refresh_quota(scheduled=True)
        waiting = restarted.quota_response(admin=True)["accounts"][0]
        self.assertEqual(len(backend.calls), before)
        self.assertEqual(waiting["poll_interval_seconds"], 120)
        self.assertEqual(waiting["retry_at"], limited_before["retry_at"])
        self.assertEqual(waiting["reason"], "upstream_http_429")
        self.assertEqual(waiting["windows"], first["windows"])
        self.assertEqual(waiting["as_of"], first["as_of"])
        self.assertTrue(waiting["stale"])
        self.assertNotIn("resets", waiting)
        self.assertNotIn("routing", waiting)

        expire_backoff(restarted)
        revision = "third"
        restarted.refresh_quota(scheduled=True)
        self.assertEqual(restarted.quota_response()["accounts"][0]["poll_interval_seconds"], 240)

        expire_backoff(restarted)
        backend.quota = original_quota
        restarted.refresh_quota(scheduled=True)
        fresh = restarted.quota_response()["accounts"][0]
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["poll_interval_seconds"], 240)
        revision = "fourth"
        before = len(backend.calls)
        restarted.refresh_quota(scheduled=True)
        waiting = restarted.quota_response(admin=True)["accounts"][0]
        self.assertEqual(len(backend.calls), before)
        self.assertEqual(waiting["next_poll_at"], fresh["next_poll_at"])
        self.assertEqual(waiting["reason"], "quota_awaiting_sample")
        self.assertEqual(waiting["windows"], fresh["windows"])
        self.assertEqual(waiting["as_of"], fresh["as_of"])
        self.assertTrue(waiting["stale"])
        self.assertNotIn("resets", waiting)
        self.assertNotIn("routing", waiting)
        self.assertEqual(restarted.quota_response()["windows"]["five_hour"]["known_accounts"], 0)
        code, public = self.get("/v1/quota", "test-key-a")
        self.assertEqual(code, 200)
        self.assertEqual(public["accounts"][0]["windows"], fresh["windows"])
        self.assertTrue(public["accounts"][0]["stale"])
        restarted.refresh_quota(scheduled=True)
        self.assertEqual(len(backend.calls), before)
        self.assertEqual(restarted.quota_response()["accounts"][0]["as_of"], fresh["as_of"])

        old_snapshot = json.loads(restarted.store.meta("quota_snapshot"))
        old_snapshot["accounts"][0]["next_poll_at"] = "2000-01-01T00:00:00+00:00"
        restarted.store.meta("quota_snapshot", json.dumps(old_snapshot))
        backend.quota = lambda index: {"five_hour": {"utilization": 60}, "seven_day": {"utilization": 40}}
        restarted.refresh_quota(scheduled=True)
        recovered = restarted.quota_response()["accounts"][0]
        self.assertFalse(recovered["stale"])
        self.assertEqual(recovered["windows"]["five_hour"]["remaining_percent"], 40)
        self.assertNotEqual(recovered["as_of"], fresh["as_of"])

        restarted.config["quota_bindings"]["main.json"]["credential"] = "replacement.json"
        rebound = restarted.quota_response()["accounts"][0]
        self.assertNotIn("next_poll_at", rebound)
        self.assertEqual(rebound["windows"], {})

    def test_old_numbers_stay_visible_when_new_sample_has_no_numbers(self):
        backend = self.paired_backend()
        self.observer.refresh_quota()
        first = self.observer.quota_response()["accounts"][0]
        backend.quota = lambda index: {"five_hour": None, "seven_day": None}
        self.observer.refresh_quota()
        account = self.observer.quota_response()["accounts"][0]
        self.assertEqual(account["reason"], "quota_windows_unknown")
        self.assertTrue(account["stale"])
        self.assertEqual(account["windows"], first["windows"])
        self.assertEqual(account["as_of"], first["as_of"])

    def test_reused_credential_slot_never_shows_a_different_or_unverified_principal(self):
        for initial, replacement in ((None, "owner@example.invalid"),
                                     ("owner@example.invalid", None),
                                     ("owner@example.invalid", "other@example.invalid")):
            with self.subTest(initial=initial, replacement=replacement):
                backend = FakeBackend()
                original_accounts = backend.accounts
                backend.accounts = lambda: [dict(original_accounts()[0], email=initial, updated_at="first")]
                self.observer.backend = backend
                self.observer.refresh_quota()
                self.assertTrue(self.observer.quota_response()["accounts"][0]["windows"])
                backend.accounts = lambda: [dict(original_accounts()[0], email=replacement, updated_at="second")]
                backend.fail_quota = True
                self.observer.refresh_quota()
                account = self.observer.quota_response()["accounts"][0]
                self.assertEqual(account["windows"], {})
                self.assertIsNone(account["as_of"])

    def test_backoff_survives_source_metadata_change_and_disable_reenable(self):
        backend = self.paired_backend()
        original_accounts = backend.accounts
        source = {'updated_at': 'first', 'disabled': False}
        def accounts():
            entries = original_accounts()
            entries[0]['disabled'] = source['disabled']
            entries[1]['updated_at'] = source['updated_at']
            return entries
        backend.accounts = accounts
        def limited(index):
            backend.calls.append(index)
            raise QuotaError('upstream_http_429', 429, 172800)
        backend.quota = limited
        self.observer.refresh_quota()
        self.assertEqual(len(backend.calls), 1)
        key = 'quota_backoff:' + self.observer.store.digest('quota-source:quota-index')
        self.assertNotIn('quota-index', key)
        with self.observer.store.db() as con:
            con.execute('DELETE FROM metadata WHERE key=?', (key,))
        self.observer.refresh_quota()
        self.assertEqual(len(backend.calls), 1)
        self.assertIsNotNone(self.observer.store.meta(key))
        source['updated_at'] = 'second'
        self.observer.refresh_quota()
        self.assertEqual(len(backend.calls), 1)
        source['disabled'] = True
        self.observer.refresh_quota()
        source['disabled'] = False
        restarted = Observer(self.observer.config)
        restarted.backend = backend
        restarted.refresh_quota()
        self.assertEqual(len(backend.calls), 1)

    def test_legacy_backoff_migrates_even_if_revision_changed_or_account_disabled(self):
        for disabled_first in (False, True):
            with self.subTest(disabled_first=disabled_first):
                backend = self.paired_backend()
                original_accounts = backend.accounts
                source = {'updated_at': 'first', 'disabled': False}
                def accounts():
                    entries = original_accounts()
                    entries[0]['disabled'] = source['disabled']
                    entries[1]['updated_at'] = source['updated_at']
                    return entries
                backend.accounts = accounts
                def limited(index):
                    backend.calls.append(index)
                    raise QuotaError('upstream_http_429', 429, 3600)
                backend.quota = limited
                key = 'quota_backoff:' + self.observer.store.digest('quota-source:quota-index')
                account = 'account-' + self.observer.store.digest('account:model-index')[:12]
                legacy_key = 'quota_legacy_backoff:' + account
                consumed_key = 'quota_legacy_consumed:' + account
                with self.observer.store.db() as con:
                    con.execute('DELETE FROM metadata WHERE key IN (?,?,?)', (key, legacy_key, consumed_key))
                self.observer.store.meta('quota_snapshot', '{}')
                self.observer.refresh_quota()
                self.assertEqual(len(backend.calls), 1)
                snapshot = json.loads(self.observer.store.meta('quota_snapshot'))
                for account in snapshot['accounts']:
                    account.pop('source_identity', None)
                self.observer.store.meta('quota_snapshot', json.dumps(snapshot))
                with self.observer.store.db() as con:
                    con.execute('DELETE FROM metadata WHERE key=?', (key,))
                source['updated_at'] = 'second'
                source['disabled'] = disabled_first
                self.observer.refresh_quota()
                source['disabled'] = False
                self.observer.refresh_quota()
                self.assertEqual(len(backend.calls), 1)

    def test_replacing_a_source_does_not_inherit_new_format_backoff(self):
        backend = self.paired_backend()
        original_accounts = backend.accounts
        source = {'index': 'quota-index'}
        def accounts():
            entries = original_accounts()
            entries[1]['auth_index'] = source['index']
            return entries
        backend.accounts = accounts
        def quota(index):
            backend.calls.append(index)
            if index == 'quota-index':
                raise QuotaError('upstream_http_429', 429, 3600)
            return {'five_hour': {'utilization': 20}}
        backend.quota = quota
        self.observer.refresh_quota()
        source['index'] = 'new-quota-index'
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, ['quota-index', 'new-quota-index'])
        self.assertIsNone(self.observer.store.quota_backoff('new-quota-index'))

    def test_migrated_legacy_backoff_does_not_follow_later_rebinding(self):
        backend = self.paired_backend()
        account = 'account-' + self.observer.store.digest('account:model-index')[:12]
        self.observer.store.meta('quota_snapshot', json.dumps({'accounts': [
            {'id': account, 'retry_at': retry_at_after(3600)}]}))
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, [])
        original = backend.accounts
        def rebound():
            entries = original()
            entries[1]['auth_index'] = 'new-quota-index'
            return entries
        backend.accounts = rebound
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, ['new-quota-index'])
        self.assertIsNone(self.observer.store.quota_backoff('new-quota-index'))

    def test_shared_source_migrates_all_legacy_deadlines_before_query(self):
        backend = self.paired_backend()
        original = backend.accounts
        backend.accounts = lambda: [
            {'name':'other.json', 'auth_index':'other-model', 'provider':'claude', 'disabled':False},
            *original()]
        self.observer.config['quota_bindings']['other.json'] = {
            'credential':'quota.json', 'expected_email':'owner@example.invalid'}
        account = 'account-' + self.observer.store.digest('account:model-index')[:12]
        self.observer.store.meta('quota_snapshot', json.dumps({'accounts': [
            {'id':account, 'retry_at':retry_at_after(3600)}]}))
        self.observer.refresh_quota()
        self.assertEqual(backend.calls, [])

    def test_rebound_source_does_not_display_previous_sources_deadline(self):
        backend = self.paired_backend()
        def limited(index):
            raise QuotaError('upstream_http_429', 429, 7200 if index == 'quota-index' else 180)
        backend.quota = limited
        self.observer.refresh_quota()
        account = 'account-' + self.observer.store.digest('account:model-index')[:12]
        with self.assertRaises(QuotaError):
            self.observer.query_quota('new-quota-index', account)
        for admin in (False, True):
            result = self.observer.quota_response(admin=admin)
            retry = dt.datetime.fromisoformat(result['accounts'][0]['retry_at'])
            self.assertLess((retry - dt.datetime.now(dt.timezone.utc)).total_seconds(), 200)

    def test_manual_refresh_reports_rate_limit_and_local_throttle(self):
        backend = self.paired_backend()
        def limited(index):
            raise QuotaError("upstream_http_429", 429)
        backend.quota = limited
        self.observer.quota_last_attempt = 0
        self.assertEqual(self.observer.quota_control({"action": "refresh"})["status"], "rate_limited")
        self.assertEqual(self.observer.quota_control({"action": "refresh"})["status"], "throttled")


if __name__ == "__main__":
    unittest.main()
