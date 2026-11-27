"""A fake OddsPapi v4 server shaped like the public docs, with a scripted slate of games."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

KEY = "test-key"
NBA, NFL = 132, 31
ML, TOT, PROP = 111, 1012, 9000

MARKETS = [
    {"marketId": ML, "marketLength": 2, "marketName": "Moneyline", "playerProp": False, "sportId": 11,
     "handicap": 0, "period": "fulltime", "marketType": "moneyline",
     "outcomes": [{"outcomeId": 111, "outcomeName": "1"}, {"outcomeId": 112, "outcomeName": "2"}]},
    {"marketId": TOT, "marketLength": 2, "marketName": "Total Points 220.5", "playerProp": False, "sportId": 11,
     "handicap": 220.5, "period": "fulltime", "marketType": "totals",
     "outcomes": [{"outcomeId": 1012, "outcomeName": "Over"}, {"outcomeId": 1013, "outcomeName": "Under"}]},
    {"marketId": PROP, "marketLength": 2, "marketName": "Over Under Player Points (incl. overtime)", "playerProp": True,
     "sportId": 11, "handicap": 25.5, "period": "result", "marketType": "playertotals-points",
     "outcomes": [{"outcomeId": 9000, "outcomeName": "Over"}, {"outcomeId": 9001, "outcomeName": "Under"}]},
]


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Slate:
    """Games relative to the moment the server starts."""

    def __init__(self):
        now = datetime.now(timezone.utc)
        self.start = {
            "idA": now + timedelta(hours=10),   # in window
            "idB": now + timedelta(hours=30),   # in window, NFL
            "idC": now - timedelta(minutes=30), # already started: must be ignored
            "idD": now + timedelta(hours=72),   # outside the 48 h window
        }
        self.tour = {"idA": NBA, "idC": NBA, "idD": NBA, "idB": NFL}
        self.sport = {NBA: 11, NFL: 13}
        self.teams = {"idA": (3409, 3410), "idB": (501, 502), "idC": (3411, 3412), "idD": (3413, 3414)}
        # prices[book][fixture][market] = {outcome: price} (props use player key "77")
        self.prices = {
            "pinnacle": {
                "idA": {ML: {111: 1.909, 112: 1.990}, TOT: {1012: 1.95, 1013: 1.95}, PROP: {9000: 1.9, 9001: 1.9}},
                "idB": {ML: {111: 1.50, 112: 2.75}},
                "idC": {ML: {111: 1.90, 112: 1.90}},
                "idD": {ML: {111: 1.90, 112: 1.90}},
            },
            "draftkings": {
                "idA": {ML: {111: 1.80, 112: 2.20}, PROP: {9000: 2.05, 9001: 1.75}},
                "idB": {ML: {111: 1.45, 112: 2.80}},
                "idC": {ML: {111: 3.00, 112: 3.00}},
                "idD": {ML: {111: 2.50, 112: 2.50}},
            },
            "fanduel": {"idA": {ML: {111: 1.85, 112: 2.00}}},
            "betmgm": {"idA": {TOT: {1012: 2.10, 1013: 1.75}}},
            "caesars": {"idA": {TOT: {1012: 1.60, 1013: 2.50}}},
            "fanatics": {},
        }
        # closing history for pinnacle game A moneyline
        s = self.start["idA"]
        self.history = {"idA": {"pinnacle": {ML: {
            111: [(s - timedelta(hours=9), 1.909, True), (s - timedelta(minutes=20), 1.80, True),
                  (s - timedelta(minutes=2), 1.75, False), (s + timedelta(minutes=5), 1.20, True)],
            112: [(s - timedelta(hours=9), 1.990, True), (s - timedelta(minutes=20), 2.10, True),
                  (s - timedelta(minutes=2), 2.30, False), (s + timedelta(minutes=5), 5.00, True)],
        }}}}


class State:
    def __init__(self, request_limit=250):
        self.slate = Slate()
        self.request_limit = request_limit
        self.request_count = 0
        self.calls = []
        self.last = {}
        self.force_rate_limit_once = {"/v4/odds-by-tournaments"}
        self.lock = threading.Lock()
        self.pushes = []   # (topic, headers, body) received by the fake ntfy endpoint


def odds_fixture(st: State, fid: str, book: str):
    sl = st.slate
    p1, p2 = sl.teams[fid]
    fx = {"fixtureId": fid, "participant1Id": p1, "participant2Id": p2, "sportId": sl.sport[sl.tour[fid]],
          "tournamentId": sl.tour[fid], "seasonId": 1, "statusId": 0, "hasOdds": True,
          "startTime": iso(sl.start[fid]), "trueStartTime": None, "trueEndTime": None,
          "updatedAt": iso(datetime.now(timezone.utc)), "bookmakerOdds": {}}
    mk = sl.prices.get(book, {}).get(fid)
    if mk:
        markets = {}
        for mid, outs in mk.items():
            pk = "77" if mid == PROP else "0"
            markets[str(mid)] = {"bookmakerMarketId": f"m{mid}", "marketActive": True, "outcomes": {
                str(oid): {"players": {pk: {"active": True, "betslip": None, "bookmakerOutcomeId": str(oid),
                                            "changedAt": iso(datetime.now(timezone.utc)), "limit": 2000,
                                            "playerName": "Some Player" if mid == PROP else None, "price": p,
                                            "priceAmerican": "0", "priceFractional": "1/1", "mainLine": True,
                                            "exchangeMeta": None}}}
                for oid, p in outs.items()}}
        fx["bookmakerOdds"][book] = {"bookmakerIsActive": True, "bookmakerFixtureId": "x",
                                     "fixturePath": f"https://example.test/{book}/{fid}", "suspended": False,
                                     "markets": markets}
    return fx


COOLDOWN = {"/v4/historical-odds": 5.0, "/v4/fixtures": 2.0}
FREE = {"/v4/historical-odds", "/v4/account"}


def make_handler(st: State):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def err(self, code, ecode, msg, **extra):
            self.send(code, {"error": {"message": msg, "code": ecode, "details": msg, **extra}})

        def do_POST(self):
            u = urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode("utf-8")
            st.pushes.append((u.path.lstrip("/"), dict(self.headers), body))
            self.send(200, {"id": "x", "event": "message"})

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            path = u.path
            with st.lock:
                st.calls.append((path, q))
                if q.get("apiKey") != KEY:
                    return self.err(401, "INVALID_API_KEY", "bad key")
                billable = path not in FREE
                if billable and st.request_count >= st.request_limit:
                    return self.err(429, "REQUEST_LIMIT_EXCEEDED", f"limit {st.request_limit}")
                gap = COOLDOWN.get(path, 1.0 if path != "/v4/odds" else 0.5)
                now = time.monotonic()
                if path in st.force_rate_limit_once:
                    st.force_rate_limit_once.discard(path)
                    return self.err(429, "RATE_LIMITED", "wait", retryAfter="0.2 seconds", retryMs=200)
                if path in st.last and now - st.last[path] < gap * 0.9:
                    ms = int((gap - (now - st.last[path])) * 1000)
                    return self.err(429, "RATE_LIMITED", "wait", retryAfter=f"{ms/1000} seconds", retryMs=ms)
                st.last[path] = now
                if billable:
                    st.request_count += 1
            sl = st.slate
            if path == "/v4/account":
                return self.send(200, {"api_key": KEY, "current_subscription_id": 7, "subscriptions": [
                    {"subscription_id": 7, "is_active": True, "request_limit": st.request_limit,
                     "request_count": st.request_count, "bookmakers": {b: {} for b in sl.prices}, "sport_ids": [11, 13]}]})
            if path == "/v4/sports":
                return self.send(200, [{"sportId": 10, "slug": "soccer", "sportName": "Soccer"},
                                       {"sportId": 11, "slug": "basketball", "sportName": "Basketball"},
                                       {"sportId": 13, "slug": "american-football", "sportName": "American Football"}])
            if path == "/v4/tournaments":
                sid = int(q["sportId"])
                data = {11: [{"tournamentId": NBA, "tournamentName": "NBA", "categoryName": "USA", "futureFixtures": 300, "upcomingFixtures": 8},
                             {"tournamentId": 648, "tournamentName": "NCAA Division I", "categoryName": "USA", "futureFixtures": 900, "upcomingFixtures": 40},
                             {"tournamentId": 649, "tournamentName": "NCAA Division I, Women", "categoryName": "USA", "futureFixtures": 500, "upcomingFixtures": 20}],
                        13: [{"tournamentId": NFL, "tournamentName": "NFL", "categoryName": "USA", "futureFixtures": 120, "upcomingFixtures": 2}]}
                return self.send(200, data.get(sid, []))
            if path == "/v4/bookmakers":
                return self.send(200, [{"bookmakerName": b, "slug": b, "liveOdds": True, "cloneOf": None}
                                       for b in list(sl.prices) + ["kalshi"]])
            if path == "/v4/markets":
                return self.send(200, MARKETS)
            if path == "/v4/participants":
                sid = int(q["sportId"])
                names = {3409: "Chicago Bulls", 3410: "Milwaukee Bucks", 3411: "Boston Celtics", 3412: "New York Knicks",
                         3413: "Miami Heat", 3414: "Orlando Magic", 501: "Kansas City Chiefs", 502: "Buffalo Bills"}
                want = {11: [3409, 3410, 3411, 3412, 3413, 3414], 13: [501, 502]}[sid]
                return self.send(200, {str(i): names[i] for i in want})
            if path == "/v4/odds-by-tournaments":
                tids = [int(x) for x in q["tournamentIds"].split(",")]
                if len(tids) > 3:
                    return self.err(400, "INVALID_PARAMETER", "max 3 tournaments")
                book = q["bookmaker"]
                return self.send(200, [odds_fixture(st, fid, book) for fid in sl.start if sl.tour[fid] in tids])
            if path == "/v4/historical-odds":
                fid = q["fixtureId"]
                books = q.get("bookmakers", "").split(",")
                if len(books) > 3:
                    return self.err(400, "TOO_MANY_BOOKMAKERS", "max 3")
                h = sl.history.get(fid)
                if not h:
                    return self.err(404, "NOT_FOUND", "no data")
                out = {"fixtureId": fid, "bookmakers": {}}
                for b in books:
                    if b not in h:
                        continue
                    out["bookmakers"][b] = {"markets": {str(mid): {"outcomes": {str(oid): {"players": {"0": [
                        {"id": i, "createdAt": t.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"), "price": p, "limit": 1000,
                         "active": a, "exchangeMeta": None} for i, (t, p, a) in reversed(list(enumerate(entries)))]}}
                        for oid, entries in outs.items()}} for mid, outs in h[b].items()}}
                return self.send(200, out)
            return self.err(404, "NOT_FOUND", path)
    return H


def serve(request_limit=250):
    st = State(request_limit)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(st))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, st, f"http://127.0.0.1:{srv.server_address[1]}"
