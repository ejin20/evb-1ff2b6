"""Minimal OddsPapi v4 client (stdlib only).

Built from the public docs at https://oddspapi.io/en/docs (read 2026-11-11):
- apiKey is a query parameter; host https://api.oddspapi.io
- each endpoint has a per-key cooldown; a 429 RATE_LIMITED body carries retryMs
- every billable call counts 1 request against the monthly quota, even on errors;
  /v4/historical-odds is free, /v4/account is unmetered
- quota exhaustion is a 429 with code REQUEST_LIMIT_EXCEEDED (retrying won't help)
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

DEFAULT_HOST = "https://api.oddspapi.io"

# Minimum seconds between calls to the same endpoint (from the docs' Errors page).
COOLDOWN = {
    "/v4/historical-odds": 5.0, "/v4/players": 5.0,
    "/v4/fixtures": 2.0, "/v4/settlements": 2.0,
    "/v4/fixture": 0.5, "/v4/odds": 0.5,
}
DEFAULT_COOLDOWN = 1.0
FREE_ENDPOINTS = {"/v4/historical-odds", "/v4/account"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code, self.body = status, code, body


class QuotaExhausted(ApiError):
    pass


class BudgetExceeded(Exception):
    """Raised by the client before sending a call that would break the local budget."""


class OddsPapi:
    def __init__(self, api_key: Optional[str] = None, host: Optional[str] = None,
                 timeout: float = 30.0, on_billable: Optional[Callable[[str], None]] = None,
                 allow_billable: Optional[Callable[[str], bool]] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api_key = api_key or os.environ.get("ODDSPAPI_KEY", "")
        if not self.api_key:
            raise SystemExit("No API key. Set ODDSPAPI_KEY or put api_key in config.json.")
        self.host = (host or os.environ.get("ODDSPAPI_HOST") or DEFAULT_HOST).rstrip("/")
        self.timeout = timeout
        self._last: Dict[str, float] = {}
        self.on_billable = on_billable          # called after each billable call is sent
        self.allow_billable = allow_billable    # called before; False -> BudgetExceeded
        self.sleep = sleep
        self.billable_calls = 0

    # -------------------------------------------------------------- core
    def get(self, path: str, params: Optional[Dict[str, Any]] = None,
            headers: Optional[Dict[str, str]] = None, max_retries: int = 4) -> Any:
        billable = path not in FREE_ENDPOINTS
        if billable and self.allow_billable and not self.allow_billable(path):
            raise BudgetExceeded(f"request budget would be exceeded by {path}")
        q = {k: v for k, v in (params or {}).items() if v is not None}
        q["apiKey"] = self.api_key
        url = f"{self.host}{path}?{urllib.parse.urlencode(q)}"
        for attempt in range(max_retries + 1):
            self._wait_cooldown(path)
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "ev-scanner/1.0",
                                                       **(headers or {})})
            self._last[path] = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    if billable:
                        self._count(path)
                    return json.loads(raw.decode("utf-8")) if raw else None
            except urllib.error.HTTPError as e:
                body = _read_json(e)
                err = (body or {}).get("error", body) if isinstance(body, dict) else {}
                err = err if isinstance(err, dict) else {}
                code = str(err.get("code", ""))
                msg = str(err.get("message", e.reason))
                # The docs say errors from the endpoint still count; keys/quota rejections don't.
                if billable and e.code not in (401,) and code not in ("REQUEST_LIMIT_EXCEEDED", "RATE_LIMITED", "INVALID_API_KEY", "MISSING_API_KEY"):
                    self._count(path)
                if e.code == 429 and code == "REQUEST_LIMIT_EXCEEDED":
                    raise QuotaExhausted(e.code, code, msg, body)
                if e.code == 429 and attempt < max_retries:
                    wait_ms = err.get("retryMs")
                    self.sleep((float(wait_ms) / 1000 if wait_ms else 2.0 ** attempt) + 0.05)
                    continue
                if e.code in (500, 502, 503, 504) and attempt < max_retries:
                    self.sleep(min(30.0, 2.0 * 2 ** attempt))
                    continue
                raise ApiError(e.code, code or "HTTP_ERROR", msg, body)
            except urllib.error.URLError as e:
                if attempt < max_retries:
                    self.sleep(min(30.0, 2.0 * 2 ** attempt))
                    continue
                raise ApiError(0, "NETWORK", str(e.reason))
        raise ApiError(0, "RETRIES", f"gave up on {path}")

    def _wait_cooldown(self, path: str) -> None:
        gap = COOLDOWN.get(path, DEFAULT_COOLDOWN) + 0.05
        last = self._last.get(path)
        if last is not None:
            wait = gap - (time.monotonic() - last)
            if wait > 0:
                self.sleep(wait)

    def _count(self, path: str) -> None:
        self.billable_calls += 1
        if self.on_billable:
            self.on_billable(path)

    # -------------------------------------------------------------- endpoints
    def account(self) -> Any:
        return self.get("/v4/account")

    def sports(self) -> Any:
        return self.get("/v4/sports", {"language": "en"})

    def tournaments(self, sport_id: int) -> Any:
        return self.get("/v4/tournaments", {"sportId": sport_id, "language": "en"})

    def bookmakers(self) -> Any:
        return self.get("/v4/bookmakers")

    def markets(self) -> Any:
        return self.get("/v4/markets", {"language": "en"})

    def participants(self, sport_id: int) -> Any:
        return self.get("/v4/participants", {"sportId": sport_id, "language": "en"})

    def odds_by_tournaments(self, bookmaker: str, tournament_ids) -> Any:
        ids = ",".join(str(t) for t in tournament_ids)
        return self.get("/v4/odds-by-tournaments",
                        {"bookmaker": bookmaker, "tournamentIds": ids, "language": "en", "verbosity": 3})

    def historical_odds(self, fixture_id: str, bookmakers) -> Any:
        return self.get("/v4/historical-odds",
                        {"fixtureId": fixture_id, "bookmakers": ",".join(bookmakers)})


def _read_json(e: urllib.error.HTTPError) -> Any:
    try:
        raw = e.read()
        return json.loads(raw.decode("utf-8")) if raw else None
    except Exception:
        return None


def find_subscription_usage(account: Any) -> Optional[Dict[str, Any]]:
    """Pull request_limit/request_count for the active subscription out of /v4/account."""
    if not isinstance(account, dict):
        return None
    subs = account.get("subscriptions") or []
    current = account.get("current_subscription_id")
    pick = None
    for s in subs if isinstance(subs, list) else []:
        if not isinstance(s, dict):
            continue
        if current is not None and s.get("subscription_id") == current:
            pick = s
            break
        if pick is None and s.get("is_active"):
            pick = s
    if pick is None and isinstance(subs, list) and subs and isinstance(subs[0], dict):
        pick = subs[0]
    if pick is None:
        return None
    try:
        return {"limit": int(pick.get("request_limit")), "used": int(pick.get("request_count")),
                "valid_until": pick.get("valid_until"),
                "bookmakers": sorted((pick.get("bookmakers") or {}).keys()) if isinstance(pick.get("bookmakers"), dict) else None,
                "sport_ids": pick.get("sport_ids")}
    except (TypeError, ValueError):
        return None
