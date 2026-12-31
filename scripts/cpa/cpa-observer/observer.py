#!/usr/bin/env python3
"""Local CPA usage collector and authenticated usage/quota read API."""
import sys

if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10+ is required. No connection or configuration changes were made.")

import argparse
import collections
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from zoneinfo import ZoneInfo
import importlib.util

_quota_spec = importlib.util.spec_from_file_location("cpa_quota_actions", Path(__file__).with_name("quota_actions.py"))
_quota_module = importlib.util.module_from_spec(_quota_spec)
_quota_spec.loader.exec_module(_quota_module)
QuotaActions, grants = _quota_module.QuotaActions, _quota_module.grants

UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC).isoformat()


def count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def cache_write_split(tokens, total):
    legacy = tokens.get("cache_creation")
    if isinstance(legacy, dict) and legacy:
        split = tuple(count(legacy.get(f"ephemeral_{ttl}_input_tokens")) for ttl in ("5m", "1h"))
    else:
        keys = {ttl: f"cache_creation_{ttl}_tokens" for ttl in ("5m", "1h", "30m", "12h")}
        if not any(key in tokens for key in keys.values()):
            return (0, 0) if total == 0 else (None, None)
        # The native queue omits buckets that the upstream did not report.
        native = {ttl: count(tokens.get(key, 0)) for ttl, key in keys.items()}
        if native["30m"] != 0 or native["12h"] != 0:
            return None, None
        split = native["5m"], native["1h"]
    if None in split or sum(split) != total:
        return None, None
    return split


def stamp(value):
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(UTC).isoformat()


def period_bounds(period, date=None, timezone="Asia/Shanghai", at=None):
    zone = ZoneInfo(timezone)
    current = at or dt.datetime.now(zone)
    if period in ("1h", "7d", "30d"):
        if date:
            raise ValueError("date does not apply to rolling periods")
        duration = {"1h": dt.timedelta(hours=1), "7d": dt.timedelta(days=7), "30d": dt.timedelta(days=30)}[period]
        return (current - duration).astimezone(UTC).isoformat(), current.astimezone(UTC).isoformat()
    if period == "all":
        if date:
            raise ValueError("date does not apply to all")
        return None, None
    if period == "day":
        day = dt.date.fromisoformat(date) if date else current.date()
        start = dt.datetime.combine(day, dt.time(), zone)
        end = start + dt.timedelta(days=1)
    elif period == "month":
        if date and not re.fullmatch(r"\d{4}-\d{2}", date):
            raise ValueError("month date must be YYYY-MM")
        year, month = map(int, date.split("-")) if date else (current.year, current.month)
        start = dt.datetime(year, month, 1, tzinfo=zone)
        end = dt.datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=zone)
    else:
        raise ValueError("period must be 1h, 7d, 30d, day, month or all")
    return start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class QuotaError(ValueError):
    def __init__(self, reason, status=None, retry_after=None):
        super().__init__(reason)
        self.reason, self.status, self.retry_after = reason, status, retry_after


def quota_requires_sign_in(source):
    if source.get("requires_sign_in") is True:
        return True
    messages = [source.get("status_message")]
    error = source.get("refresh_error")
    if isinstance(error, dict):
        messages.extend((error.get("code"), error.get("message")))
    return any(isinstance(message, str) and re.search(r"\binvalid[ _-]grant\b", message, re.IGNORECASE)
               for message in messages)


def retry_after_seconds(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    value = str(value).strip()
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0") or "0"
        # Keep extreme valid delays beyond the largest representable deadline.
        return max(1, int(digits) if len(digits) <= 18 else 10**18)
    try:
        target = parsedate_to_datetime(value)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        return max(1, math.ceil((target.astimezone(UTC) - dt.datetime.now(UTC)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return None


def response_retry_after(data):
    retry = None
    headers = data.get("header") or data.get("headers") or {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if key.lower() == "retry-after":
                for candidate in value if isinstance(value, list) else [value]:
                    seconds = retry_after_seconds(candidate)
                    if seconds is not None:
                        retry = max(retry or 0, seconds)
    return retry


def retry_at_after(delay):
    try:
        return (dt.datetime.now(UTC) + dt.timedelta(seconds=delay)).isoformat()
    except OverflowError:
        return dt.datetime.max.replace(tzinfo=UTC).isoformat()


class Backend:
    def __init__(self, base, management_key):
        self.base = base.rstrip("/")
        if urlsplit(self.base).hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("CPA backend must be local")
        self.management_key = management_key
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, payload=None, client_key=None):
        key = self.management_key if client_key is None else client_key
        headers = {"Authorization": "Bearer " + key}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, headers=headers, data=data)
        with self.opener.open(request, timeout=30) as response:
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("backend response exceeds safety limit")
            return json.loads(raw)

    def valid_key(self, key):
        try:
            data = self.request("/v1/models", client_key=key)
            return isinstance(data.get("data"), list)
        except HTTPError as error:
            if error.code in (401, 403):
                return False
            raise

    def pop_usage(self):
        data = self.request("/v8/management/observability/usage/queue?count=100")
        if not isinstance(data, list):
            raise ValueError("unexpected usage response")
        return data

    def accounts(self):
        return self.request("/v8/management/credentials").get("files", [])

    def quota(self, auth_index):
        data = self.request("/v8/management/requests/api-call", {
            "auth_index": auth_index, "method": "GET",
            "url": "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1",
            "header": {"Authorization": "Bearer $TOKEN$",
                       "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json",
                       "User-Agent": "claude-cli/2.1.321 (external, cli)"}})
        status = data.get("status_code")
        if status != 200:
            raw = data.get("body")
            try:
                body = json.loads(raw) if isinstance(raw, str) else raw
            except (ValueError, TypeError):
                body = {}
            error = body.get("error", {}) if isinstance(body, dict) else {}
            message = str(error.get("message", "")) if isinstance(error, dict) else ""
            reason = "missing_scope" if status == 403 and "user:profile" in message else "upstream_http_" + str(status)
            raise QuotaError(reason, status, response_retry_after(data))
        body = data.get("body")
        return json.loads(body) if isinstance(body, str) else body

    def refresh_credential(self, name):
        # The refresh response includes private auth metadata. Do not read or
        # decode it: the updated token remains in CPA, never in this service.
        request = Request(self.base + "/v8/management/credentials/refresh",
                          headers={"Authorization": "Bearer " + self.management_key,
                                   "Content-Type": "application/json"},
                          data=json.dumps({"name": name}).encode())
        with self.opener.open(request, timeout=45) as response:
            if response.status != 200:
                raise QuotaError("credential_refresh_failed")


class Store:
    def __init__(self, path, secret, labels, prices):
        self.path, self.secret, self.labels, self.prices = str(path), secret.encode(), labels, prices
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as con:
            con.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, timestamp TEXT NOT NULL,
                    model TEXT NOT NULL, provider TEXT NOT NULL, account_id TEXT,
                    failed INTEGER NOT NULL, input_tokens INTEGER, uncached_tokens INTEGER,
                    cache_read_tokens INTEGER, cache_write_tokens INTEGER, output_tokens INTEGER,
                    reasoning_tokens INTEGER, total_tokens INTEGER, accounting_quality TEXT,
                    latency_ms REAL, cost_low REAL, cost_high REAL, price_version TEXT);
                CREATE INDEX IF NOT EXISTS usage_client_time ON records(client_id, timestamp);
                CREATE TABLE IF NOT EXISTS cache_ttl (
                    record_id TEXT PRIMARY KEY, cache_write_5m_tokens INTEGER NOT NULL,
                    cache_write_1h_tokens INTEGER NOT NULL, cost_actual_ttl REAL);
            """)
            con.execute("INSERT OR IGNORE INTO metadata VALUES (?,?)", ("collection_started_at", now()))
        os.chmod(path, 0o600)

    @contextlib.contextmanager
    def db(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=15000")
        con.execute("PRAGMA synchronous=FULL")
        try:
            with con:
                yield con
        finally:
            con.close()

    def digest(self, text):
        return hmac.new(self.secret, text.encode(), hashlib.sha256).hexdigest()

    def client(self, key):
        return self.digest("client:" + key)

    def label(self, client):
        return self.labels.get(client, "client-" + client[:10])

    def meta(self, key, value=None):
        with self.db() as con:
            if value is not None:
                con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, value))
                return value
            row = con.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def quota_backoff(self, source, proposed=None):
        key = "quota_backoff:" + self.digest("quota-source:" + str(source))
        return self._latest_deadline(key, proposed)

    def legacy_quota_backoff(self, account, proposed=None):
        key = "quota_legacy_backoff:" + account
        if proposed is None:
            return self._latest_deadline(key)
        proposed = stamp(proposed)
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            migrated = con.execute("SELECT value FROM metadata WHERE key=?", ("quota_legacy_consumed:" + account,)).fetchone()
            row = con.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            current = stamp(row[0]) if row else None
            if (not migrated or dt.datetime.fromisoformat(proposed) > dt.datetime.fromisoformat(stamp(migrated[0]))) and (
                    not current or dt.datetime.fromisoformat(proposed) > dt.datetime.fromisoformat(current)):
                con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, proposed))
                current = proposed
            return current

    def bind_quota_source(self, account, source, old):
        identity = self.digest("quota-source:" + str(source))
        source_key = "quota_backoff:" + identity
        pending_key = "quota_legacy_backoff:" + account
        consumed_key = "quota_legacy_consumed:" + account
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            def get(key):
                row = con.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
                return stamp(row[0]) if row else None
            def later(first, second):
                if not first:
                    return second
                if not second:
                    return first
                return first if dt.datetime.fromisoformat(first) >= dt.datetime.fromisoformat(second) else second
            current, pending, consumed = get(source_key), get(pending_key), get(consumed_key)
            old_retry = stamp(old["retry_at"]) if old.get("retry_at") else None
            if old_retry and old.get("source_identity") is None and (
                    not consumed or dt.datetime.fromisoformat(old_retry) > dt.datetime.fromisoformat(consumed)):
                pending = later(pending, old_retry)
            elif old_retry and old.get("source_identity") == identity:
                current = later(current, old_retry)
            if pending:
                current = later(current, pending)
                consumed = later(consumed, pending)
                con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (consumed_key, consumed))
                con.execute("DELETE FROM metadata WHERE key=?", (pending_key,))
            if current:
                con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (source_key, current))
            con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", ("quota_account_source:" + account, identity))
            return current

    def _latest_deadline(self, key, proposed=None):
        if proposed is None:
            current = self.meta(key)
            return stamp(current) if current else None
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            current = row[0] if row else None
            if current:
                current = stamp(current)
            if proposed:
                proposed = stamp(proposed)
                if not current or dt.datetime.fromisoformat(proposed) > dt.datetime.fromisoformat(current):
                    con.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, proposed))
                    current = proposed
            return current

    def normalize(self, event):
        key = event.get("api_key")
        if not isinstance(key, str) or not key:
            key = "unattributed"
        client = self.client(key)
        tokens = event.get("tokens") or {}
        breakdown = event.get("token_breakdown") or tokens.get("token_breakdown") or {}
        quality = breakdown.get("quality", "unclassified")
        inp, out = breakdown.get("input", {}), breakdown.get("output", {})
        complete = (breakdown.get("schema_version") == 2 and quality == "complete")
        if complete:
            raw = [inp.get("total_tokens"), inp.get("uncached_tokens"), inp.get("cache_read_tokens"),
                   inp.get("cache_write_tokens"), out.get("total_tokens"), out.get("reasoning_tokens"),
                   breakdown.get("total_tokens")]
            complete = (all(count(v) is not None for v in raw)
                        and raw[0] == sum(raw[1:4]) and raw[6] == raw[0] + raw[4]
                        and raw[5] <= raw[4] and breakdown.get("unclassified_tokens", 0) == 0)
        if complete:
            input_n, uncached, read, write, output, reasoning, total = raw
        else:
            quality = "unclassified"
            input_n, output, reasoning, total = (count(tokens.get(k)) for k in
                ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"))
            uncached = read = write = None
        model = str(event.get("model") or "unknown")[:160]
        price = self.prices.get("models", {}).get(model)
        if price is None:
            for name in sorted(self.prices.get("models", {}), key=len, reverse=True):
                if re.fullmatch(re.escape(name) + r"-\d{8}", model):
                    price = self.prices["models"][name]
                    break
        write_5m = write_1h = None
        if complete:
            write_5m, write_1h = cache_write_split(tokens, write)
        low = high = actual = None
        if complete and price:
            basic = uncached * price["input"] + read * price["cache_read"] + output * price["output"]
            low = (basic + write * price["cache_write_5m"]) / 1_000_000
            high = (basic + write * price["cache_write_1h"]) / 1_000_000
            if write_5m is not None:
                actual = (basic + write_5m * price["cache_write_5m"] +
                          write_1h * price["cache_write_1h"]) / 1_000_000
                low = high = actual
        identity = str(event.get("execution_id") or event.get("request_id") or
                       json.dumps(event, sort_keys=True, separators=(",", ":")))
        account = str(event.get("auth_index") or "unknown")
        return (self.digest("event:" + identity), client, stamp(event["timestamp"]), model,
                str(event.get("provider") or "unknown")[:60], self.digest("account:" + account),
                int(bool(event.get("failed"))), input_n, uncached, read, write, output, reasoning,
                total, quality, event.get("latency_ms"), low, high,
                self.prices.get("version") if low is not None else None, write_5m, write_1h, actual)

    def ingest(self, events):
        rows, rejected = [], 0
        for event in events:
            try:
                rows.append(self.normalize(event))
            except (ValueError, TypeError, KeyError, AttributeError):
                rejected += 1
        with self.db() as con:
            inserted = 0
            for row in rows:
                cursor = con.execute("INSERT OR IGNORE INTO records VALUES (" + ",".join("?" * 19) + ")", row[:19])
                inserted += cursor.rowcount
                if cursor.rowcount and row[19] is not None:
                    con.execute("INSERT INTO cache_ttl VALUES (?,?,?,?)", (row[0], *row[19:]))
            if rejected:
                old = con.execute("SELECT value FROM metadata WHERE key='rejected_events'").fetchone()
                con.execute("INSERT OR REPLACE INTO metadata VALUES ('rejected_events',?)",
                            (str(rejected + (int(old[0]) if old else 0)),))
        return inserted, rejected

    def public_account(self, identity):
        if (isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{64}", identity)
                and identity != self.digest("account:unknown")):
            return "account-" + identity[:12]
        return None

    def aggregate(self, con, where, args, by):
        token_fields = ["input_tokens", "uncached_tokens", "cache_read_tokens", "cache_write_tokens",
                        "cache_write_5m_tokens", "cache_write_1h_tokens",
                        "output_tokens", "reasoning_tokens", "total_tokens"]
        columns, group, order = ("model", "model", "model") if by == "model" else (
            "account_id, provider, max(timestamp) last_used_at", "account_id, provider", "max(timestamp) DESC, account_id")
        sql = "SELECT " + columns + """, count(*) requests, sum(failed) failed_requests,
                 sum(input_tokens) input_tokens, sum(uncached_tokens) uncached_tokens,
                 sum(cache_read_tokens) cache_read_tokens, sum(cache_write_tokens) cache_write_tokens,
                 sum(output_tokens) output_tokens, sum(reasoning_tokens) reasoning_tokens,
                 sum(total_tokens) total_tokens, sum(cost_low) estimated_cost_usd_low,
                 sum(cost_high) estimated_cost_usd_high,
                 sum(cache_write_5m_tokens) cache_write_5m_tokens,
                 sum(cache_write_1h_tokens) cache_write_1h_tokens,
                 sum(coalesce(cost_actual_ttl, cost_high)) estimated_cost_usd,
                 sum(cache_write_tokens>0 AND cache_write_5m_tokens IS NULL) cache_ttl_unknown_requests,
                 sum(cost_low IS NOT NULL) priced_requests,
                 sum(accounting_quality!='complete') incomplete_accounting_requests
                 FROM records""" + where + " GROUP BY " + group + " ORDER BY " + order
        sql = sql.replace("FROM records", ", " + ", ".join(
            "count(" + name + ") known_" + name for name in token_fields) +
            " FROM records LEFT JOIN cache_ttl ON cache_ttl.record_id=records.id")
        rows = [dict(row) for row in con.execute(sql, args)]
        for item in rows:
            item["unknown_token_fields"] = []
            for name in token_fields:
                if item.pop("known_" + name) < item["requests"]:
                    item[name] = None
                    item["unknown_token_fields"].append(name)
            if by != "model":
                item["id"] = self.public_account(item.pop("account_id"))
        return rows

    def summary(self, client=None, period="day", date=None, recent=10):
        if not isinstance(recent, int) or isinstance(recent, bool) or not 0 <= recent <= 50:
            raise ValueError("recent must be between 0 and 50")
        start, end = period_bounds(period, date)
        clauses, args = [], []
        if client is not None:
            clauses.append("client_id=?")
            args.append(client)
        if start:
            clauses.append("timestamp>=? AND timestamp<?")
            args.extend([start, end])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.db() as con:
            con.execute("BEGIN")
            models = self.aggregate(con, where, args, "model")
            accounts = self.aggregate(con, where, args, "account")
            records = [dict(row) for row in con.execute("""SELECT timestamp, model, provider, account_id,
                failed, input_tokens, uncached_tokens, cache_read_tokens, cache_write_tokens,
                output_tokens, reasoning_tokens, total_tokens, accounting_quality, latency_ms,
                cost_low estimated_cost_usd_low, cost_high estimated_cost_usd_high,
                cache_write_5m_tokens, cache_write_1h_tokens,
                coalesce(cost_actual_ttl, cost_high) estimated_cost_usd,
                CASE WHEN cache_write_tokens>0 AND cache_write_5m_tokens IS NULL
                     THEN 1 ELSE 0 END cache_ttl_unknown_requests
                FROM records LEFT JOIN cache_ttl ON cache_ttl.record_id=records.id""" +
                where + " ORDER BY timestamp DESC, id DESC LIMIT ?", args + [recent])]
        for record in records:
            record["account_id"] = self.public_account(record["account_id"])
        totals = self.total_rows(models)
        for item in models + accounts + records:
            for name in ("estimated_cost_usd_low", "estimated_cost_usd_high", "estimated_cost_usd"):
                if item.get(name) is not None:
                    item[name] = round(item[name], 8)
        return {"scope": "own_key" if client else "administrator", "client": self.label(client) if client else None,
                "period": period, "date": date, "timezone": "Asia/Shanghai", "start_utc": start, "end_utc": end,
                "collection_started_at": self.meta("collection_started_at"),
                "last_collected_at": self.meta("collector_last_success"),
                "collector_status": self.meta("collector_status") or "starting",
                "rejected_events": int(self.meta("rejected_events") or 0),
                "history_before_collection": "not_available", "totals": totals, "models": models,
                "accounts": accounts, "recent": records, "recent_limit": recent,
                "record_unit": "upstream_execution_attempt; retries may create multiple records",
                "cost_basis": "API list-price estimate; reported cache TTL when available, otherwise 1h write rate; not subscription charges",
                "accounting_limitations": "in-memory queue can lose events on outage/restart or between pop and commit"}

    @staticmethod
    def total_rows(models):
        token_fields = ["input_tokens", "uncached_tokens", "cache_read_tokens", "cache_write_tokens",
                        "cache_write_5m_tokens", "cache_write_1h_tokens",
                        "output_tokens", "reasoning_tokens", "total_tokens"]
        fields = ["requests", "failed_requests", "input_tokens", "uncached_tokens", "cache_read_tokens",
                  "cache_write_tokens", "output_tokens", "reasoning_tokens", "total_tokens",
                  "cache_write_5m_tokens", "cache_write_1h_tokens", "cache_ttl_unknown_requests",
                  "estimated_cost_usd_low", "estimated_cost_usd_high", "estimated_cost_usd", "priced_requests",
                  "incomplete_accounting_requests"]
        totals = {}
        for name in fields:
            values = [row[name] for row in models if row[name] is not None]
            if name in token_fields and any(row[name] is None for row in models):
                totals[name] = None
            else:
                totals[name] = sum(values) if values else (None if "cost" in name else 0)
        for name in ("estimated_cost_usd_low", "estimated_cost_usd_high", "estimated_cost_usd"):
            if totals[name] is not None:
                totals[name] = round(totals[name], 8)
        return totals

    def overview(self, client):
        if not client:
            raise ValueError("overview requires an authenticated client")
        cutoff = dt.datetime.now(UTC)
        windows = []
        with self.db() as con:
            con.execute("BEGIN")
            metadata = dict(con.execute("SELECT key, value FROM metadata"))
            for period in ("1h", "7d", "30d", "all"):
                start, _ = period_bounds(period, at=cutoff)
                end = cutoff.isoformat()
                where, args = " WHERE client_id=? AND timestamp<?", [client, end]
                if start:
                    where += " AND timestamp>=?"
                    args.append(start)
                models = self.aggregate(con, where, args, "model")
                totals = self.total_rows(models)
                for model in models:
                    for name in ("estimated_cost_usd_low", "estimated_cost_usd_high", "estimated_cost_usd"):
                        if model[name] is not None:
                            model[name] = round(model[name], 8)
                windows.append({"period": period, "start_utc": start, "end_utc": end,
                                "totals": totals, "models": models})
        return {"scope": "own_key", "period": "overview", "timezone": "Asia/Shanghai",
                "as_of": cutoff.isoformat(), "windows": windows,
                "collection_started_at": metadata.get("collection_started_at"),
                "last_collected_at": metadata.get("collector_last_success"),
                "collector_status": metadata.get("collector_status", "starting"),
                "rejected_events": int(metadata.get("rejected_events", 0)),
                "history_before_collection": "not_available",
                "cost_basis": "Stored API list-price estimates, not subscription charges; check priced_requests coverage",
                "cache_hit_rate_basis": "sum(cache_read_tokens) / sum(input_tokens); unknown if incomplete or input is zero",
                "accounting_limitations": "retained observations only; collector outages can leave gaps"}


def quota_windows(body):
    result = {}
    if not isinstance(body, dict):
        raise ValueError("invalid quota response")
    for name, value in body.items():
        if name == "iguana_necktie":
            name = "seven_day_fable"
        if not re.fullmatch(r"(?:five_hour|seven_day)(?:_[a-z0-9_]+)?", name):
            continue
        value = value if isinstance(value, dict) else {}
        used = value.get("utilization")
        if not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= used <= 100 or not math.isfinite(used):
            result[name] = {"used_percent": None, "remaining_percent": None, "resets_at": None}
            continue
        reset = value.get("resets_at")
        try:
            reset = stamp(reset) if reset else None
        except (ValueError, TypeError):
            reset = None
        result[name] = {"used_percent": used, "remaining_percent": round(100 - used, 4), "resets_at": reset}
    if not result:
        raise ValueError("no quota windows returned")
    return result


class Observer:
    def __init__(self, config):
        self.config = config
        prices = json.loads(Path(config["prices_file"]).read_text())
        self.store = Store(config["database"], config["hmac_secret"], config.get("labels", {}), prices)
        self.backend = Backend(config["cpa_base_url"], config["management_key"])
        self.stop = threading.Event()
        self.auth_cache, self.rate = {}, collections.OrderedDict()
        self.lock = threading.Lock()
        self.quota_lock = threading.Lock()
        self.quota_last_attempt = 0.0
        self.actions = QuotaActions(self)

    def quota_source(self, entry, by_name):
        binding = self.config.get("quota_bindings", {}).get(entry.get("name"))
        if binding is None:
            return entry
        if not isinstance(binding, dict) or not binding.get("credential") or not binding.get("expected_email"):
            raise QuotaError("invalid_quota_binding")
        expected = binding['expected_email']
        if not isinstance(expected, str) or not expected.strip():
            raise QuotaError('invalid_quota_binding')
        logical_email = entry.get('email')
        if logical_email is not None and (not isinstance(logical_email, str) or
                logical_email.strip() and logical_email.strip().casefold() != expected.strip().casefold()):
            raise QuotaError('quota_identity_mismatch')
        source = by_name.get(binding["credential"])
        if not source or source.get("provider") != "claude" or not source.get("disabled"):
            raise QuotaError("quota_source_must_be_disabled")
        if str(source.get("email", "")).strip().casefold() != expected.strip().casefold():
            raise QuotaError("quota_identity_mismatch")
        return source

    def binding_fingerprints(self, name):
        bindings = self.config.get('quota_bindings', {})
        if not isinstance(bindings, dict) or not isinstance(name, str) or not name:
            raise ValueError('invalid_quota_binding')
        value = json.dumps(bindings.get(name), sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        return self.store.digest('quota-binding-name:' + name), self.store.digest('quota-binding-value:' + value)

    def source_backoff(self, source_index, account_id=None):
        if not account_id:
            return self.store.quota_backoff(source_index)
        snapshot = json.loads(self.store.meta("quota_snapshot") or "{}")
        old = next((a for a in snapshot.get("accounts", []) if a.get("id") == account_id), {})
        return self.store.bind_quota_source(account_id, source_index, old)

    def migrate_known_backoffs(self, entries, previous=None):
        previous = previous if previous is not None else json.loads(self.store.meta('quota_snapshot') or '{}')
        for old in previous.get('accounts', []):
            if old.get('retry_at') and not old.get('source_identity'):
                self.store.legacy_quota_backoff(old['id'], old['retry_at'])
        by_name = {entry.get('name'): entry for entry in entries if entry.get('name')}
        bindings = self.config.get('quota_bindings', {})
        sources = {binding.get('credential') for binding in bindings.values() if isinstance(binding, dict)}
        for entry in entries:
            if entry.get('provider') != 'claude' or entry.get('name') in sources or not entry.get('auth_index'):
                continue
            try:
                source = self.quota_source(entry, by_name)
                if source.get('auth_index'):
                    identity = 'account-' + self.store.digest('account:' + entry['auth_index'])[:12]
                    self.source_backoff(source['auth_index'], identity)
                    binding = bindings.get(entry.get('name')) or {}
                    email = binding.get('expected_email') or source.get('email')
                    logical_email = entry.get('email')
                    if (isinstance(email, str) and email.strip() and
                            (logical_email is None or isinstance(logical_email, str) and
                             (not logical_email.strip() or logical_email.strip().casefold() == email.strip().casefold()))):
                        principal = self.store.digest('reset-principal:' + email.strip().casefold())
                        self.store.meta('reset_account_principal:' + identity, principal)
                    else:
                        self.store.meta('reset_account_principal:' + identity, '')
            except QuotaError:
                continue

    def require_source_ready(self, source_index, account_id=None):
        retry_at = self.source_backoff(source_index, account_id)
        if retry_at and dt.datetime.fromisoformat(retry_at) > dt.datetime.now(UTC):
            raise QuotaError("quota_backoff")

    def require_quota_authorized(self, entry, source):
        if source is not entry and quota_requires_sign_in(source):
            raise QuotaError("quota_reauthorization_required")

    def remember_backoff(self, source_index, status, retry_after):
        if status == 429 or retry_after:
            delay = max(120 if status == 429 else 1, retry_after or 0)
            self.store.quota_backoff(source_index, retry_at_after(delay))

    def record_response_backoff(self, source_index, data):
        status = data.get("status_code")
        if type(status) is int and status >= 400:
            self.remember_backoff(source_index, status, response_retry_after(data))

    def query_quota(self, source_index, account_id=None):
        self.require_source_ready(source_index, account_id)
        try:
            return self.backend.quota(source_index)
        except QuotaError as error:
            self.remember_backoff(source_index, error.status, error.retry_after)
            raise

    def quota_control(self, data):
        action = data.get("action")
        if action == "read":
            return self.quota_response(admin=True)
        if action not in ("refresh", "redeem"):
            raise ValueError("invalid_action")
        if not self.quota_lock.acquire(blocking=False):
            return {"status": "busy", "snapshot": self.quota_response(admin=True)}
        try:
            if action == "refresh":
                if time.monotonic() - self.quota_last_attempt < 30:
                    return {"status": "throttled", "snapshot": self.quota_response(admin=True)}
                self._refresh_quota()
                snapshot = self.quota_response(admin=True)
                failed = [a for a in snapshot["accounts"] if a["enabled"] and a["stale"]]
                status = "rate_limited" if any(a.get("reason") == "upstream_http_429" for a in failed) else "unavailable" if failed else "ok"
                return {"status": status, "snapshot": snapshot}
            operation, fresh = self.actions.redeem(data.get("account_id"), data.get("grant_id"), data.get("operation_id"), data.get("actor", "admin"), include_fresh=True)
            # Refresh even after an ambiguous answer, but NEVER retry redemption automatically.
            if fresh:
                try:
                    self._refresh_quota()
                except Exception:
                    self.store.meta("quota_status", "error:reset_refresh_failed")
            return {"status": "ok", "result": operation["result"], "snapshot": self.quota_response(admin=True)}
        finally:
            self.quota_lock.release()

    def allowed_request(self, key):
        identity = self.store.client(key)
        minute = int(time.monotonic() / 60)
        with self.lock:
            for bucket in ("global", identity):
                last, count_n = self.rate.get(bucket, (minute, 0))
                count_n = count_n if last == minute else 0
                if count_n >= (600 if bucket == "global" else 60):
                    return False
                self.rate[bucket] = (minute, count_n + 1)
            while len(self.rate) > 2048:
                self.rate.popitem(last=False)
        return True

    def authenticate(self, key):
        identity = self.store.client(key)
        with self.lock:
            expires = self.auth_cache.get(identity, 0)
        if expires > time.monotonic():
            return identity
        if not self.backend.valid_key(key):
            return None
        with self.lock:
            self.auth_cache = {k: v for k, v in self.auth_cache.items() if v > time.monotonic()}
            self.auth_cache[identity] = time.monotonic() + 5
        return identity

    def collect(self):
        while not self.stop.is_set():
            try:
                for _ in range(20):
                    rows = self.backend.pop_usage()
                    self.store.ingest(rows)
                    if len(rows) < 100:
                        break
                self.store.meta("collector_last_success", now())
                self.store.meta("collector_status", "ok")
            except Exception as error:
                self.store.meta("collector_status", "error:" + type(error).__name__)
            self.stop.wait(self.config.get("usage_poll_seconds", 3))

    def refresh_quota(self, *, scheduled=False):
        with self.quota_lock:
            self._refresh_quota(scheduled=scheduled)

    def _refresh_quota(self, *, scheduled=False):
        self.quota_last_attempt = time.monotonic()
        base_interval = self.config.get("quota_poll_seconds", 60)
        previous = json.loads(self.store.meta("quota_snapshot") or "{}")
        known = {a["id"]: a for a in previous.get("accounts", [])}
        previous_principals = previous.get("display_principals", {})
        display_principals = {}
        display_fields = ("windows", "unknown_windows", "as_of")
        accounts = []
        entries = self.backend.accounts()
        self.migrate_known_backoffs(entries, previous)
        by_name = {entry.get("name"): entry for entry in entries if entry.get("name")}
        bindings = self.config.get("quota_bindings", {})
        sources = {binding.get("credential") for binding in bindings.values() if isinstance(binding, dict)}
        for entry in entries:
            if entry.get("provider") != "claude":
                continue
            if entry.get("name") in sources:
                continue  # Quota-only credentials do not add an account to the pool.
            index = entry.get("auth_index")
            if not index:
                continue
            identity = "account-" + self.store.digest("account:" + index)[:12]
            active = not entry.get("disabled", False)
            item = {"id": identity, "enabled": active, "status": "disabled" if not active else "unknown",
                    "windows": {}, "as_of": None, "stale": True}
            if isinstance(entry.get('name'), str) and entry['name']:
                item['binding_name'] = self.store.digest('quota-binding-name:' + entry['name'])
            old = known.get(identity, {})
            if not active:
                item.update({k: old[k] for k in ("retry_at", "source_revision", "source_identity") if k in old})
            if active:
                source_index = None
                same_source = False
                cached_display = {}
                cached_principal = None
                try:
                    source = self.quota_source(entry, by_name)
                    source_index = source.get("auth_index")
                    if not source_index:
                        raise QuotaError("quota_source_missing")
                    # Source fingerprint prevents reusing stale windows from a
                    # removed or changed binding after a configuration update.
                    revision = self.store.digest("quota-source:" + str(source_index) + ":" + str(source.get("updated_at", "")))
                    item["source_revision"] = revision
                    item["source_identity"] = self.store.digest("quota-source:" + str(source_index))
                    item['source_verified'] = True
                    item['binding_name'], item['binding_revision'] = self.binding_fingerprints(entry.get('name'))
                    needs_sign_in = quota_requires_sign_in(source)
                    separate_source = source is not entry
                    query_suspended = separate_source and needs_sign_in
                    if needs_sign_in:
                        item["quota_auth_status"] = "reauthorize"
                    same_binding = (old.get('source_verified') is True and
                                    old.get('source_identity') == item['source_identity'] and
                                    old.get('binding_name') == item['binding_name'] and
                                    old.get('binding_revision') == item['binding_revision'])
                    email = source.get("email")
                    principal = (self.store.digest("quota-display-principal:" + email.strip().casefold())
                                 if isinstance(email, str) and email.strip() else None)
                    previous_principal = previous_principals.get(identity)
                    same_principal = principal is not None and principal == previous_principal
                    same_source = (same_binding and old.get("source_revision") == revision
                                   and (previous_principal is None or same_principal))
                    if same_source or (same_binding and same_principal):
                        cached_display = {k: old[k] for k in display_fields if k in old}
                        cached_principal = previous_principal
                    interval = max(base_interval, old.get("poll_interval_seconds", base_interval)) if same_binding else base_interval
                    item["poll_interval_seconds"] = interval
                    retry_at = self.source_backoff(source_index, identity)
                    next_poll = old.get("next_poll_at") if scheduled else None
                    current_time = dt.datetime.now(UTC)
                    shared_sample = (source_index == index and same_binding and same_principal and
                                     bool(cached_display.get("windows") and cached_display.get("as_of")))
                    recovered = separate_source and old.get("quota_auth_status") == "reauthorize" and not needs_sign_in
                    wait_for_poll = (not recovered and same_binding and (same_source or shared_sample or interval > base_interval) and
                                     next_poll and dt.datetime.fromisoformat(next_poll) > current_time)
                    cached_fields = ("status", "reason", "resets", "routing", "stale")
                    if retry_at and dt.datetime.fromisoformat(retry_at) > current_time:
                        item.update(cached_display)
                        if same_source and not query_suspended:
                            item.update({k: old[k] for k in cached_fields if k in old})
                        item.update(status="unavailable", stale=True,
                                    reason="upstream_http_429" if same_binding and old.get("reason") == "upstream_http_429" else "quota_backoff")
                        item["retry_at"] = retry_at
                        if same_binding and not query_suspended and old.get("next_poll_at"):
                            item["next_poll_at"] = old["next_poll_at"]
                    elif query_suspended:
                        item.update(cached_display)
                        item.update(status="unavailable", reason="quota_reauthorization_required", stale=True)
                    elif wait_for_poll:
                        item.update(cached_display)
                        if same_source:
                            item.update({k: old[k] for k in cached_fields if k in old})
                        elif shared_sample:
                            # Forwarding activity can update this shared credential between quota polls.
                            item.update({k: old[k] for k in ("status", "reason", "stale") if k in old})
                        if item["status"] == "unknown" or (item["as_of"] is None and item.get("reason") is None):
                            item.update(status="unavailable", reason="quota_awaiting_sample", stale=True)
                        item["next_poll_at"] = next_poll
                    else:
                        try:
                            quota = self.query_quota(source_index, identity)
                        except QuotaError as error:
                            if error.status != 401 or error.retry_after or not source.get("name"):
                                raise
                            self.backend.refresh_credential(source["name"])
                            item.pop("quota_auth_status", None)
                            quota = self.query_quota(source_index, identity)
                        windows = quota_windows(quota)
                        item.update(windows={k: v for k, v in windows.items() if v["remaining_percent"] is not None},
                                    unknown_windows={k: v for k, v in windows.items() if v["remaining_percent"] is None},
                                    status="ok", as_of=now(), stale=False)
                        if not item["windows"]:
                            item.update(status="unavailable", reason="quota_windows_unknown", stale=True)
                        item["next_poll_at"] = (dt.datetime.now(UTC) + dt.timedelta(seconds=interval)).isoformat()
                        item["resets"] = grants(quota)
                        self.actions.recover(entry, item)
                        if not item["windows"] and cached_display.get("windows"):
                            item.update(cached_display)
                        elif item["windows"]:
                            cached_principal = principal
                except Exception as error:
                    item.update(windows={}, unknown_windows={}, as_of=None, status="unavailable", stale=True,
                                reason=error.reason if isinstance(error, QuotaError) else "quota_lookup_failed")
                    item.update(cached_display)
                    if old.get("retry_at") and (not source_index or not old.get("source_identity")
                                                or old.get("source_identity") == item.get("source_identity")):
                        item["retry_at"] = old["retry_at"]
                        if not source_index:
                            item.update({k: old[k] for k in ("source_revision", "source_identity") if k in old})
                    if same_source:
                        item.update({k: old[k] for k in ("resets", "routing") if k in old})
                    if isinstance(error, QuotaError) and error.status == 429:
                        interval = max(base_interval, min(900, max(120, item.get("poll_interval_seconds", base_interval) * 2)))
                        item["poll_interval_seconds"] = interval
                        delay = max(interval, error.retry_after or 0)
                        item["retry_at"] = retry_at_after(delay)
                        if source_index:
                            item["retry_at"] = self.store.quota_backoff(source_index, item["retry_at"])
                    elif isinstance(error, QuotaError) and error.retry_after:
                        item["retry_at"] = retry_at_after(error.retry_after)
                        if source_index:
                            item["retry_at"] = self.store.quota_backoff(source_index, item["retry_at"])
                if cached_principal and item["as_of"] and item["windows"]:
                    display_principals[identity] = cached_principal
            # Keep stored windows numeric for older readers during a rollback.
            unknown = item.setdefault("unknown_windows", {})
            for name, window in list(item["windows"].items()):
                if window.get("remaining_percent") is None:
                    unknown[name] = item["windows"].pop(name)
            accounts.append(item)
        self.store.meta("quota_snapshot", json.dumps({"checked_at": now(), "accounts": accounts,
                                                      "display_principals": display_principals}))
        enabled = [a for a in accounts if a["enabled"]]
        self.store.meta("quota_status", "unavailable" if enabled and all(a["stale"] for a in enabled) else "partial" if any(a["stale"] for a in enabled) else "ok")

    def quota_worker(self):
        while not self.stop.is_set():
            try:
                self.refresh_quota(scheduled=True)
            except Exception as error:
                self.store.meta("quota_status", "error:" + type(error).__name__)
            self.stop.wait(self.config.get("quota_poll_seconds", 60))

    def quota_response(self, admin=False):
        data = json.loads(self.store.meta("quota_snapshot") or "{}")
        accounts = data.get("accounts", [])
        max_age = self.config.get("quota_poll_seconds", 60) * 2 + 30
        backoff_active = False
        unverified_active = False
        bindings = self.config.get('quota_bindings', {})
        helper_names = set()
        if isinstance(bindings, dict):
            helper_names = {self.store.digest('quota-binding-name:' + binding['credential'])
                            for binding in bindings.values() if isinstance(binding, dict) and
                            isinstance(binding.get('credential'), str) and binding['credential']}
        current_accounts = [account for account in accounts if account.get('binding_name') not in helper_names]
        pool_reconfigured = len(current_accounts) != len(accounts)
        accounts = current_accounts
        current_bindings = {self.binding_fingerprints(name)[0]: self.binding_fingerprints(name)[1]
                            for name in bindings} if isinstance(bindings, dict) else {}
        default_binding = self.store.digest('quota-binding-value:null') if isinstance(bindings, dict) else None
        legacy_reset_pending = False
        if admin:
            with self.store.db() as con:
                for (raw,) in con.execute("SELECT value FROM metadata WHERE key LIKE 'reset_operation:%'"):
                    prior = json.loads(raw)
                    if not prior.get('reset_principal') and (prior.get('result') == 'unknown' or
                            prior.get('result') == 'preflight' and prior.get('ledger_version') != 2 and
                            time.time() - prior.get('created', 0) < self.actions.PREFLIGHT_LEASE_SECONDS):
                        legacy_reset_pending = True
                        break
        for account in accounts:
            account.pop("source_revision", None)
            snapshot_source = account.pop("source_identity", None)
            source_verified = account.pop('source_verified', False) is True
            binding_name = account.pop('binding_name', None)
            binding_revision = account.pop('binding_revision', None)
            binding_verified = bool(binding_name and binding_revision and
                                    current_bindings.get(binding_name, default_binding) == binding_revision)
            binding_changed = bool(binding_name and binding_revision and not binding_verified)
            source_identity = self.store.meta("quota_account_source:" + account["id"]) or snapshot_source
            retry_at = account.get("retry_at") if not snapshot_source or snapshot_source == source_identity else None
            if binding_changed:
                source_identity = retry_at = None
            if not snapshot_source or not source_verified or not binding_verified or source_identity and snapshot_source != source_identity:
                reason = ((account.get('reason') or 'quota_source_unverified') if not snapshot_source or not source_verified or not binding_verified
                          else 'quota_source_changed')
                if binding_changed or reason in ("quota_awaiting_sample", "quota_reauthorization_required"):
                    reason = "quota_source_unverified"
                account.update(windows={}, stale=True, status="unavailable", reason=reason, as_of=None)
                unverified_active = unverified_active or account.get('enabled', False)
                if snapshot_source:
                    account.pop("retry_at", None)
                account.pop("next_poll_at", None)
                account.pop("unknown_windows", None)
                account.pop("quota_auth_status", None)
                account.pop("resets", None)
                account.pop("routing", None)
            legacy = self.store.legacy_quota_backoff(account["id"])
            if legacy and (not retry_at or dt.datetime.fromisoformat(legacy) > dt.datetime.fromisoformat(retry_at)):
                retry_at = legacy
            if source_identity:
                current = self.store.meta("quota_backoff:" + source_identity)
                if current and (not retry_at or dt.datetime.fromisoformat(current) > dt.datetime.fromisoformat(retry_at)):
                    retry_at = current
            if retry_at and dt.datetime.fromisoformat(retry_at) > dt.datetime.now(UTC):
                account.update(retry_at=retry_at, stale=True, status="unavailable",
                               reason=account.get("reason") if account.get("reason") == "upstream_http_429" else "quota_backoff")
                backoff_active = backoff_active or account.get("enabled", False)
            else:
                account.pop("retry_at", None)
                if account.get("reason") in ("upstream_http_429", "quota_backoff"):
                    account["reason"] = ("quota_reauthorization_required" if account.get("quota_auth_status") == "reauthorize"
                                         else "quota_awaiting_sample")
            account["windows"].update(account.pop("unknown_windows", {}))
            if not admin:
                account.pop("resets", None)
                account.pop("routing", None)
            else:
                op = json.loads(self.store.meta("reset_operation:" + account["id"]) or "{}")
                principal = self.store.meta('reset_account_principal:' + account['id'])
                shared = json.loads(self.store.meta('reset_principal:' + principal) or '{}') if principal else {}
                account["reset_pending"] = legacy_reset_pending or any(item.get('result') == 'unknown' or
                    (item.get('result') == 'preflight' and
                     time.time() - item.get('created', 0) < self.actions.PREFLIGHT_LEASE_SECONDS)
                    for item in (op, shared))
            as_of = account.get("as_of")
            age_limit = max(max_age, account.get("poll_interval_seconds", 0) * 2 + 30)
            if not as_of or (dt.datetime.now(UTC) - dt.datetime.fromisoformat(as_of)).total_seconds() > age_limit:
                account["stale"] = True
        names = sorted({w for account in accounts for w in account["windows"]})
        windows = {}
        for name in names:
            values = [a["windows"][name]["remaining_percent"] for a in accounts if name in a["windows"]
                      and not a["stale"] and type(a["windows"][name].get("remaining_percent")) in (int, float)]
            windows[name] = {"known_accounts": len(values),
                             "remaining_percent": values[0] if len(accounts) == 1 and len(values) == 1 else None,
                             "min_remaining_percent": min(values) if values else None,
                             "max_remaining_percent": max(values) if values else None,
                             "resets_at": accounts[0]["windows"][name]["resets_at"] if len(accounts) == 1 else None}
        query_status = self.store.meta("quota_status") or "starting"
        if (backoff_active or unverified_active or pool_reconfigured) and query_status in ("ok", "partial", "unavailable", "starting"):
            enabled = [a for a in accounts if a["enabled"]]
            query_status = "unavailable" if all(a["stale"] for a in enabled) else "partial"
        return {"scope": "shared_pool", "provider": "claude", "checked_at": data.get("checked_at"),
                "stale": not accounts or any(a["enabled"] and a["stale"] for a in accounts),
                "accounts_total": len(accounts), "accounts_enabled": sum(a["enabled"] for a in accounts),
                "accounts_with_fresh_quota": sum(not a["stale"] for a in accounts),
                "windows": windows, "accounts": accounts,
                "query_status": query_status,
                "unit": "percentage_of_provider_usage_window; not tokens or cash balance"}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, observer):
        self.observer = observer
        self.slots = threading.BoundedSemaphore(24)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "CPAObserver/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(35)

    def log_message(self, *args):
        pass  # Never log headers, client-supplied paths or credentials.

    def answer(self, status, body):
        encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        observer = self.server.observer
        path = urlsplit(self.path)
        if path.path == "/healthz":
            self.answer(200, {"status": "ok", "collector_status": observer.store.meta("collector_status"),
                              "quota_status": observer.store.meta("quota_status")})
            return
        if path.path not in ("/v1/usage", "/v1/quota"):
            self.answer(404, {"error": "not_found"})
            return
        auth = self.headers.get("Authorization", "")
        if not auth.lower().startswith("bearer ") or not 1 <= len(auth[7:]) <= 1024:
            self.answer(401, {"error": "invalid_api_key"})
            return
        key = auth[7:]
        if not observer.allowed_request(key):
            self.answer(429, {"error": "rate_limited"})
            return
        try:
            client = observer.authenticate(key)
            if client is None:
                self.answer(401, {"error": "invalid_api_key"})
                return
            query = parse_qs(path.query, keep_blank_values=True, max_num_fields=8)
            if any(len(v) != 1 for v in query.values()):
                raise ValueError("duplicate parameters")
            if path.path == "/v1/quota":
                if query:
                    raise ValueError("quota accepts no account selectors")
                result = observer.quota_response()
            else:
                if set(query) - {"period", "date", "recent"}:
                    raise ValueError("unsupported query parameter")
                recent = query.get("recent", ["10"])[0]
                if not re.fullmatch(r"[0-9]{1,2}", recent) or int(recent) > 50:
                    raise ValueError("recent must be between 0 and 50")
                period = query.get("period", ["day"])[0]
                if period == "overview":
                    if set(query) != {"period"}:
                        raise ValueError("overview accepts no date or recent")
                    result = observer.store.overview(client)
                else:
                    result = observer.store.summary(client, period, query.get("date", [None])[0], int(recent))
            self.answer(200, result)
        except ValueError:
            self.answer(400, {"error": "invalid_query"})
        except Exception:
            self.answer(503, {"error": "backend_unavailable"})

    def do_POST(self):
        observer = self.server.observer
        if self.path != "/internal/quota":
            return self.answer(405, {"error": "method_not_allowed"})
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode(), ("Bearer " + observer.config["management_key"]).encode()):
            return self.answer(401, {"error": "unauthorized"})
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError("invalid_body")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096 or self.headers.get("Content-Type") != "application/json":
                raise ValueError("invalid_body")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("invalid_body")
            self.answer(200, observer.quota_control(data))
        except ValueError:
            self.answer(400, {"error": "invalid_reset_or_refresh"})
        except Exception:
            self.answer(503, {"error": "quota_control_unavailable"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/etc/cpa-observer/config.json")
    parser.add_argument("--import-backlog", nargs="*")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--period", default="day", choices=["day", "month", "all"])
    parser.add_argument("--date")
    args = parser.parse_args()
    os.umask(0o077)
    config = json.loads(Path(args.config).read_text())
    observer = Observer(config)
    if args.import_backlog is not None:
        for filename in args.import_backlog:
            inserted, rejected = observer.store.ingest(json.loads(Path(filename).read_text()))
            print(json.dumps({"inserted": inserted, "rejected": rejected}))
        return
    if args.report:
        clients = set(config.get("labels", {}))
        with observer.store.db() as con:
            clients.update(row[0] for row in con.execute("SELECT DISTINCT client_id FROM records"))
        print(json.dumps([observer.store.summary(c, args.period, args.date) for c in sorted(clients)], ensure_ascii=False))
        return
    workers = []
    for target in (observer.collect, observer.quota_worker):
        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        workers.append(worker)
    server = Server(("127.0.0.1", config.get("port", 8318)), observer)
    def stop(*_):
        observer.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        observer.stop.set()
        server.server_close()
        for worker in workers:
            worker.join(timeout=35)


if __name__ == "__main__":
    main()
