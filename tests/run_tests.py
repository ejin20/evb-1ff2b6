"""End-to-end and unit checks. Runs the CLI against a local mock of the OddsPapi API.

  python tests/run_tests.py
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import engine  # noqa: E402
import ev_math as em  # noqa: E402
import mock_server  # noqa: E402
from oddspapi import OddsPapi, QuotaExhausted  # noqa: E402

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  -> {detail}"))


def close(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) <= tol


# ====================================================================== math
def test_math():
    print("math")
    check("american -110 -> 1.909", close(em.american_to_decimal(-110), 1.909090909))
    check("american +150 -> 2.5", close(em.american_to_decimal(150), 2.5))
    check("decimal 2.5 -> +150", em.decimal_to_american(2.5) == 150)
    check("decimal 1.5 -> -200", em.decimal_to_american(1.5) == -200)
    p = em.devig_multiplicative([1.909090909, 1.909090909])
    check("multiplicative -110/-110 -> 50/50", close(p[0], 0.5) and close(p[1], 0.5))
    p = em.devig_multiplicative([1.5, 2.75])
    want = (1 / 1.5) / (1 / 1.5 + 1 / 2.75)
    check("multiplicative 1.5/2.75 by hand", close(p[0], want))
    pw = em.devig_power([1.25, 4.5])
    check("power de-vig sums to 1", close(sum(pw), 1.0, 1e-9))
    check("power gives favourite more than multiplicative",
          pw[0] > em.devig_multiplicative([1.25, 4.5])[0])
    check("power on fair prices is identity", close(em.devig_power([2.0, 2.0])[0], 0.5))
    p3 = em.devig([2.5, 3.4, 3.0])
    check("three-way de-vig sums to 1", close(sum(p3), 1.0, 1e-12))
    check("EV 50% at 2.10 = +5%", close(em.ev_per_dollar(0.5, 2.1), 0.05))
    check("Kelly 50% at 2.10 = 4.545%", close(em.kelly_fraction(0.5, 2.1), 0.05 / 1.1))
    check("Kelly is zero without edge", em.kelly_fraction(0.45, 2.0) == 0.0)
    s = em.suggested_stake(0.5, 2.1, 1000, 0.25, 0.02)
    check("quarter-Kelly stake $11 on $1,000", s == 11.0, s)
    s = em.suggested_stake(0.7, 2.1, 1000, 1.0, 0.02)
    check("stake capped at 2% of bankroll", s == 20.0, s)
    # Kalshi: 40c contract, fee ceil(0.07*.4*.6*100)/100 = ceil(1.68)/100 = 0.02
    check("Kalshi fee on 1 contract at 40c rounds up to 2c", close(em.kalshi_effective_decimal(0.40, contracts=1), 1 / 0.42))
    check("Kalshi fee on 100 contracts at 40c is 1.68c each", close(em.kalshi_effective_decimal(0.40, contracts=100), 1 / 0.4168))
    check("Kalshi fee without rounding", close(em.kalshi_effective_decimal(0.40), 1 / 0.4168))
    ci = em.mean_ci([0.01, 0.03, -0.01, 0.02])
    check("mean_ci mean", close(ci["mean"], 0.0125))
    check("combine_fair averages and renormalises", close(em.combine_fair([[0.5, 0.5], [0.6, 0.4]])[0], 0.55))


# ====================================================================== engine unit
def test_engine_parsing():
    print("engine")
    st = mock_server.State()
    payload = [mock_server.odds_fixture(st, "idA", "pinnacle")]
    fx, q = engine.parse_odds_payload(payload, "pinnacle")
    check("parse finds fixture", "idA" in fx)
    check("parse reads moneyline price", close(q["idA"][111][112]["0"].price, 1.990))
    check("parse keeps prop player key", "77" in q["idA"][9000][9000])
    m = engine.parse_markets(mock_server.MARKETS)
    check("markets parsed with outcome names", m[111]["outcomes"] == {111: "1", 112: "2"})
    d = engine.parse_iso("2025-12-07T22:50:48.515996+00:00")
    check("parses 6-digit fractions with offset", d is not None and d.tzinfo is not None)
    # a self-arbitraging sharp market is rejected
    bad = {"pinnacle": {"x": {111: {111: {"0": engine.Quote(2.2)}, 112: {"0": engine.Quote(2.2)}}}}}
    check("sharp market with negative margin is skipped", not engine.fair_lines(bad, m, ["pinnacle"]))
    gone = {"pinnacle": {"x": {111: {111: {"0": engine.Quote(1.9)}, 112: {"0": engine.Quote(1.9, active=False)}}}}}
    check("incomplete sharp market is skipped", not engine.fair_lines(gone, m, ["pinnacle"]))


def test_arbs():
    print("arbitrage")
    m = engine.parse_markets(mock_server.MARKETS)
    start = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    fx = {"g": {"start_time": start, "p1_name": "A", "p2_name": "B"}}
    Q = engine.Quote
    quotes = {"fanduel": {"g": {111: {111: {"0": Q(2.10)}, 112: {"0": Q(1.80)}}}},
              "betmgm": {"g": {111: {111: {"0": Q(1.85)}, 112: {"0": Q(2.05)}}}}}
    cfg = {"target_books": ["fanduel", "betmgm"]}
    arbs = engine.find_arbs(quotes, m, fx, cfg)
    want = 1 / (1 / 2.10 + 1 / 2.05) - 1
    check("finds the cross-book arb", len(arbs) == 1 and close(arbs[0].profit, want), arbs)
    one = {"fanduel": {"g": {111: {111: {"0": Q(2.10)}, 112: {"0": Q(2.10)}}}}}
    check("arb with every leg at one book is dropped as a glitch", engine.find_arbs(one, m, fx, {"target_books": ["fanduel"]}) == [])
    if arbs:
        a = arbs[0]
        ret = [sh * p for (o, b, p, q), sh in zip(a.legs, a.stakes)]
        check("stake split returns the same whichever side wins", close(ret[0], ret[1]) and close(ret[0], 1 + want))
        check("legs use the best book per side", [l[1] for l in a.legs] == ["fanduel", "betmgm"])
        check("clean arb has no warnings", a.warnings == [])
    quotes["betmgm"]["g"][111][112]["0"] = Q(1.90)
    check("no arb when prices add above 100%", engine.find_arbs(quotes, m, fx, cfg) == [])
    cfg["fees"] = {"fanduel": {"type": "commission", "rate": 0.5}}
    quotes["betmgm"]["g"][111][112]["0"] = Q(2.05)
    check("fees are applied before checking for an arb", engine.find_arbs(quotes, m, fx, cfg) == [])
    fx["g"]["start_time"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    check("started games are skipped", engine.find_arbs(quotes, m, fx, {"target_books": ["fanduel", "betmgm"]}) == [])


def test_links_and_stale():
    print("links and stale prices")
    u = "https://sportsbook.draftkings.com/event/1?outcomes=0QA392437665#2380418947_13L92483Q1205098879Q20"
    check("'#' in a DraftKings bet link is encoded so DK gets the whole bet ID",
          engine.fix_link(u) == u.replace("#", "%23"))
    check("Fanatics links (PointsBet's old site in OddsPapi) open Fanatics Sportsbook",
          engine.fix_link("https://pointsbet.com.au/sports/3012129") == "https://sportsbook.fanatics.com/")
    check("old-style DraftKings IDs (0ML) open the game page",
          engine.fix_link("https://sportsbook.draftkings.com/event/9?outcomes=0ML87387249_1") == "https://sportsbook.draftkings.com/event/9")
    o = "https://sportsbook.example.com/addToBetslip?id=12#34"
    check("'#' in other books' bet links is encoded", engine.fix_link(o) == o.replace("#", "%23"))
    check("links without '#' are unchanged", engine.fix_link("https://x/e?outcomes=0ML1_3") == "https://x/e?outcomes=0ML1_3")
    m = engine.parse_markets(mock_server.MARKETS)
    now = datetime.now(timezone.utc)
    start = (now + timedelta(hours=5)).isoformat()
    Q = engine.Quote
    old = (now - timedelta(hours=9)).isoformat()
    quotes = {"pinnacle": {"g": {111: {111: {"0": Q(1.95)}, 112: {"0": Q(1.95)}}}},
              "draftkings": {"g": {111: {111: {"0": Q(2.10, changed_at=old)}, 112: {"0": Q(1.75, changed_at=now.isoformat())}}}}}
    fair = engine.fair_lines(quotes, m, ["pinnacle"])
    flags = engine.find_flags(quotes, fair, {"g": {"start_time": start}}, {"target_books": ["draftkings"]}, now)
    check("price unchanged for 9 hours is marked suspicious (may be pulled)",
          len(flags) == 1 and flags[0].suspicious and "hasn't changed" in " ".join(flags[0].reasons), [(f.suspicious, f.reasons) for f in flags])
    quotes["draftkings"]["g"][111][111]["0"] = Q(2.10, changed_at=(now - timedelta(hours=1)).isoformat())
    flags = engine.find_flags(quotes, fair, {"g": {"start_time": start}}, {"target_books": ["draftkings"]}, now)
    check("recently updated price is not marked stale", len(flags) == 1 and not flags[0].suspicious)


def test_kalshi_fee_in_flags():
    print("kalshi")
    m = engine.parse_markets(mock_server.MARKETS)
    start = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    Q = engine.Quote
    quotes = {"pinnacle": {"g": {111: {111: {"0": Q(1.95)}, 112: {"0": Q(1.95)}}}},
              "kalshi": {"g": {111: {111: {"0": Q(1 / 0.45)}, 112: {"0": Q(1 / 0.57)}}}}}
    fair = engine.fair_lines(quotes, m, ["pinnacle"])
    cfg = {"target_books": ["kalshi"], "fees": {"kalshi": {"type": "kalshi_taker", "rate": 0.07}}}
    flags = engine.find_flags(quotes, fair, {"g": {"start_time": start}}, cfg)
    want = 0.5 / (0.45 + 0.07 * 0.45 * 0.55) - 1
    check("Kalshi flag edge is after the taker fee", len(flags) == 1 and close(flags[0].edge, want), [f.edge for f in flags])


def test_grouping():
    print("grouping")
    import report
    base = {"fixture_id": "g", "market_type": "totals", "period": "result", "player_key": "0"}
    rows = [dict(base, outcome_name="Over", market_id=1, book="dk", first_edge=0.03),
            dict(base, outcome_name="Over", market_id=2, book="dk", first_edge=0.05),
            dict(base, outcome_name="Over", market_id=1, book="fd", first_edge=0.02),
            dict(base, outcome_name="Under", market_id=1, book="fd", first_edge=0.04),
            dict(base, outcome_name="Over", market_id=1, book="dk", period="p2", first_edge=0.03)]
    out = report.dedupe_positions(rows, "first_edge")
    check("one position per side, part of game kept separate", len(out) == 3, out)
    over = [r for r in out if r["outcome_name"] == "Over" and r["period"] == "result"][0]
    check("the best line is the one kept", over["first_edge"] == 0.05)


# ====================================================================== end to end
def run(cfg_path, *args, env):
    r = subprocess.run([sys.executable, os.path.join(ROOT, "evscan.py"), "--config", cfg_path, *args],
                       capture_output=True, text=True, env=env, timeout=180)
    return r.returncode, r.stdout + r.stderr


def test_end_to_end():
    print("end to end")
    srv, st, url = mock_server.serve(request_limit=250)
    tmp = tempfile.mkdtemp(prefix="evscan_")
    cfg_path = os.path.join(tmp, "config.json")
    with open(cfg_path, "w") as f:
        json.dump({"request_reserve": 0, "ntfy_topic": "evscan-test", "ntfy_server": url}, f)
    env = {**os.environ, "ODDSPAPI_KEY": mock_server.KEY, "ODDSPAPI_HOST": url}
    try:
        rc, out = run(cfg_path, "discover", env=env)
        check("discover exits 0", rc == 0, out)
        cfg = json.load(open(cfg_path))
        names = [(l["name"], l["tournament_id"]) for l in cfg["leagues"]]
        check("discover picks NFL, NBA and men's NCAA", names == [("NFL", 31), ("NBA", 132), ("NCAAB", 648)], names)
        check("discover does not write the env API key to disk", cfg.get("api_key") == "")
        disc_cost = st.request_count
        check("discover costs 5 requests", disc_cost == 5, disc_cost)

        rc, out = run(cfg_path, "plan", env=env)
        check("plan reports 6 requests per scan", "One scan costs 6 requests" in out, out)

        rc, out = run(cfg_path, "scan", env=env)
        check("scan exits 0", rc == 0, out)
        scan_cost = st.request_count - disc_cost
        check("scan cost = 6 odds calls + 2 team-name lists", scan_cost == 8, scan_cost)
        odds_calls = [q for p, q in st.calls if p == "/v4/odds-by-tournaments"]
        check("never asks for more than 3 tournaments per call",
              all(len(q["tournamentIds"].split(",")) <= 3 for q in odds_calls))
        check("survived a RATE_LIMITED reply by waiting retryMs",
              not st.force_rate_limit_once and rc == 0 and len(odds_calls) == 7)

        db = sqlite3.connect(os.path.join(tmp, "ev_data", "ev.sqlite"))
        db.row_factory = sqlite3.Row
        flags = {(r["fixture_id"], r["book"], r["outcome_id"]): dict(r) for r in db.execute("SELECT * FROM flags")}
        check("three game-line flags plus one player prop", len(flags) == 4, list(flags))
        p2 = (1 / 1.990) / (1 / 1.909 + 1 / 1.990)
        dk = flags.get(("idA", "draftkings", 112))
        check("DraftKings 2.20 on team 2 flagged", dk is not None)
        if dk:
            check("its fair probability matches a hand calculation", close(dk["first_fair_p"], p2))
            check("its edge matches a hand calculation", close(dk["first_edge"], p2 * 2.2 - 1))
            want_stake = math.floor(1000 * min(0.25 * (p2 * 2.2 - 1) / 1.2, 0.02))
            check("its stake is quarter-Kelly, rounded down", dk["stake"] == want_stake, (dk["stake"], want_stake))
            check("its outcome name maps to the team", dk["outcome_name"] == "2")
        mgm = flags.get(("idA", "betmgm", 1012))
        check("BetMGM Over 2.10 against 50/50 is +5%", mgm is not None and close(mgm["first_edge"], 0.05))
        cz = flags.get(("idA", "caesars", 1013))
        check("Caesars +25% is marked suspicious", cz is not None and cz["suspicious"] == 1)
        check("game already started is ignored", not any(k[0] == "idC" for k in flags))
        check("game outside 48 h is ignored", not any(k[0] == "idD" for k in flags))
        pr = flags.get(("idA", "draftkings", 9000))
        check("player prop flagged against the sharp prop price, with the player's name",
              pr is not None and close(pr["first_edge"], 0.5 * 2.05 - 1) and pr["player_name"] == "Some Player"
              and pr["player_key"] == "77", pr)
        check("small-negative FanDuel price not flagged", not any(k[1] == "fanduel" for k in flags))
        fx = db.execute("SELECT p1_name, p2_name FROM fixtures WHERE fixture_id='idA'").fetchone()
        check("team names filled in", tuple(fx) == ("Chicago Bulls", "Milwaukee Bucks"), tuple(fx))

        pushes = [x for x in st.pushes if x[0] == "evscan-test"]
        check("phone alert sent for each new high-confidence bet", len(pushes) == 2, [(h.get("Title"), b) for _, h, b in pushes])
        titles = " | ".join(h.get("Title", "") for _, h, b in pushes)
        check("alert names the bet, book and edge", "Milwaukee Bucks to win" in titles and "draftkings" in titles and "+" in titles, titles)
        check("alert body carries the board ID and stake", all("board ID" in b and "stake $" in b for _, h, b in pushes))
        check("suspicious bet is not alerted", "caesars" not in titles)
        check("player prop not sent as a phone alert", "Some Player" not in titles)
        board = open(os.path.join(tmp, "ev_data", "board.html")).read()
        if os.environ.get("EV_BOARD_COPY"):
            open(os.environ["EV_BOARD_COPY"], "w").write(board)
        bd = json.loads(board.split("const D=", 1)[1].split(";\nconst $=", 1)[0])
        p1 = (1 / 1.909) / (1 / 1.909 + 1 / 1.990)
        dk = [r for r in bd["promos"] if r["book"] == "draftkings"]
        pb = (1 / 2.75) / (1 / 1.5 + 1 / 2.75)
        conv = {(r["fixture_id"], r["outcome_id"]): r["conv"] for r in dk}
        check("promo pool: DraftKings game lines with fair_p x profit",
              set(conv) == {("idA", 111), ("idA", 112), ("idB", 111), ("idB", 112)} and close(conv[("idB", 112)], pb * 1.8)
              and close(conv[("idA", 112)], (1 - p1) * 1.2), conv)
        check("promo pool leaves out props, started games and low-confidence markets",
              all(r["player_key"] == "0" and r["fixture_id"] not in ("idC", "idD") for r in bd["promos"]))
        lk = {(r["book"], r["fixture_id"], r["outcome_id"]): r for r in bd["likely"]}
        pa = (1 / 1.5) / (1 / 1.5 + 1 / 2.75)
        check("likely legs: favourites with a reliable fair price (Chiefs at DraftKings)",
              ("draftkings", "idB", 111) in lk and close(lk[("draftkings", "idB", 111)]["fair_p"], pa), list(lk))
        check("likely legs: nothing under 55% or from low-confidence markets",
              all(r["fair_p"] >= 0.55 and r["fixture_id"] != "idD" for r in bd["likely"]))
        og = {g["fixture_id"]: g for g in bd["odds"]["games"]}
        check("odds screen lists upcoming games only", set(og) == {"idA", "idB", "idD"}, list(og))
        ml = [m for m in og["idA"]["markets"] if m["type"] == "moneyline"][0]
        t2 = [o for o in ml["outs"] if o["name"] == "2"][0]
        check("odds screen: every book's price on each side", t2["px"]["draftkings"][0] == 2.2 and t2["px"]["fanduel"][0] == 2.0
              and t2["px"]["pinnacle"][0] == 1.99, t2)
        check("odds screen: edge of each price against fair", close(t2["px"]["draftkings"][1], (1 - p1) * 2.2 - 1, 1e-3))
        check("odds screen includes main total", any(m["type"] == "totals" and m["handicap"] == 220.5 for m in og["idA"]["markets"]))
        check("board shows board IDs", "Board ID" in board)
        check("board written with data", "Milwaukee Bucks" in board and "draftkings" in board)
        check("board embeds no API key", mock_server.KEY not in board)
        data0 = json.loads(board.split("const D=", 1)[1].split(";\nconst $=", 1)[0])
        soft = {d["book"]: d for d in data0["softness"]}
        bz = data0["boosts"]
        check("boost checker lists the main book's bets with fair chances",
              bz["book"] == "draftkings" and len(bz["legs"]) > 0 and all(0 < x[2] < 1 for x in bz["legs"])
              and all(isinstance(x[3], dict) and x[3] for x in bz["legs"]), bz.get("book"))
        check("boost checker includes game lines and props",
              any(x[5] == 0 for x in bz["legs"]) and any(x[5] == 1 for x in bz["legs"]))
        check("boost checker labels props with the player's name",
              all(not x[1].startswith("Player ") for x in bz["legs"] if x[5]), [x[1] for x in bz["legs"] if x[5]][:3])
        check("board has a Boosts tab and a shortest-odds promo filter", 'data-t="boosts"' in board and 'id="pn"' in board)
        check("book softness covers the target books", {"draftkings", "fanduel"} <= set(soft), list(soft))
        p1 = (1 / 1.909) / (1 / 1.909 + 1 / 1.990)
        fd = sorted([p1 * 1.85 - 1, (1 - p1) * 2.00 - 1])
        check("FanDuel softness = median of its edges vs fair", close(soft["fanduel"]["median"], fd[1]), soft.get("fanduel"))
        check("board includes the Arbs tab", 'data-t="arbs"' in board and '"arbs": [' in board)

        n_push = len(st.pushes)
        # second scan: metadata is cached, price moves, flag count grows
        st.slate.prices["draftkings"]["idA"][ML][112] = 2.25
        before = st.request_count
        rc, out = run(cfg_path, "scan", env=env)
        check("second scan costs only the 6 odds calls", st.request_count - before == 6, st.request_count - before)
        dk = dict(db.execute("SELECT * FROM flags WHERE fixture_id='idA' AND book='draftkings'").fetchone())
        check("flag keeps first price and updates last price",
              close(dk["first_price"], 2.2) and close(dk["last_price"], 2.25) and dk["seen_count"] == 2)
        n_flags = db.execute("SELECT COUNT(*) FROM flags").fetchone()[0]
        check("no duplicate flags across scans", n_flags == 4, n_flags)
        check("no repeat alert for a bet already flagged", len(st.pushes) == n_push, st.pushes[n_push:])

        # bet tracker: log the DraftKings bet as cash and the BetMGM one as a bonus bet
        dk_id = db.execute("SELECT flag_id FROM flags WHERE book='draftkings'").fetchone()[0]
        mgm_id = db.execute("SELECT flag_id FROM flags WHERE book='betmgm'").fetchone()[0]
        rc, out = run(cfg_path, "bet", str(dk_id), "10", "--price", "+120", env=env)
        check("log a cash bet by board ID", rc == 0 and "Logged bet #1" in out, out)
        rc, out = run(cfg_path, "bet", str(mgm_id), "25", "--bonus", env=env)
        check("log a bonus bet at the board price", rc == 0 and "Logged bet #2" in out and "(bonus)" in out, out)
        rc, out = run(cfg_path, "bet", "99999", "10", env=env)
        check("unknown board ID is refused", rc != 0 and "no board ID" in out, out)

        # edge disappears -> flag no longer live, but kept for grading
        st.slate.prices["caesars"]["idA"][TOT] = {1012: 1.85, 1013: 1.85}
        run(cfg_path, "scan", env=env)
        live = db.execute("SELECT live FROM flags WHERE book='caesars'").fetchone()[0]
        check("vanished edge drops off the board", live == 0)

        # grading: pretend game A started a minute ago
        s = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.execute("UPDATE fixtures SET start_time=? WHERE fixture_id='idA'", (s.strftime("%Y-%m-%dT%H:%M:%S.000Z"),))
        db.commit()
        st.slate.history = {"idA": {"pinnacle": {ML: {
            111: [(s - timedelta(hours=9), 1.909, True), (s - timedelta(minutes=20), 1.80, True),
                  (s - timedelta(minutes=2), 1.75, False), (s + timedelta(seconds=30), 1.20, True)],
            112: [(s - timedelta(hours=9), 1.990, True), (s - timedelta(minutes=20), 2.10, True),
                  (s - timedelta(minutes=2), 2.30, False), (s + timedelta(seconds=30), 5.00, True)]}}}}
        before = st.request_count
        rc, out = run(cfg_path, "grade", env=env)
        check("grade exits 0", rc == 0, out)
        check("grading spends no billable requests", st.request_count == before, st.request_count - before)
        g = dict(db.execute("SELECT * FROM flags WHERE fixture_id='idA' AND book='draftkings'").fetchone())
        cp = (1 / 2.10) / (1 / 1.80 + 1 / 2.10)
        check("closing fair uses last ACTIVE pre-start price", close(g["close_fair_p"], cp), g["close_fair_p"])
        check("CLV = first price x closing fair - 1", close(g["clv"], 2.2 * cp - 1), g["clv"])
        tot = dict(db.execute("SELECT * FROM flags WHERE book='betmgm'").fetchone())
        check("flag without closing data is marked, not guessed", tot["clv"] is None and tot["graded_ts"] is not None)
        rc, out = run(cfg_path, "report", env=env)
        board = open(os.path.join(tmp, "ev_data", "board.html")).read()
        data = json.loads(board.split("const D=", 1)[1].split(";\nconst $=", 1)[0])
        check("results summary counts the graded flag", data["summary"]["n"] == 1, data["summary"])
        check("results summary CLV matches", close(data["summary"]["clv"], 2.2 * cp - 1))

        rc, out = run(cfg_path, "settle", "1", "win", env=env)
        check("settle a bet", rc == 0 and "win" in out, out)
        rc, out = run(cfg_path, "settle", "2", "loss", env=env)
        sys.path.insert(0, ROOT)
        import tracker
        from store import Store
        s2 = tracker.summary(Store(os.path.join(tmp, "ev_data", "ev.sqlite")))
        check("cash profit = stake x (price - 1) on a win", close(s2["profit"], 10 * 1.2), s2["profit"])
        check("a losing bonus bet costs no cash", close(s2["bonus_cash"], 0.0) and s2["bonus_n"] == 1)
        b1 = [b for b in s2["bets"] if b["bet_id"] == 1][0]
        check("bet CLV uses the price you got and the graded close", close(b1["clv"], 2.2 * cp - 1), b1["clv"])
        check("expected profit uses the fair price when logged", close(b1["expected"], 10 * (b1["fair_p"] * 2.2 - 1)))
        board = open(os.path.join(tmp, "ev_data", "board.html")).read()
        check("Results tab shows My bets", '"mybets": {' in board and '"n": 2' in board)
        rc, out = run(cfg_path, "export", env=env)
        check("export writes CSV", rc == 0 and os.path.exists(os.path.join(tmp, "ev_data", "flags.csv")))
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_budget_guard():
    print("budget")
    srv, st, url = mock_server.serve(request_limit=10)
    tmp = tempfile.mkdtemp(prefix="evscan_")
    cfg_path = os.path.join(tmp, "config.json")
    with open(cfg_path, "w") as f:
        json.dump({"request_reserve": 0, "leagues": [{"name": "NBA", "sport_id": 11, "tournament_id": 132}]}, f)
    env = {**os.environ, "ODDSPAPI_KEY": mock_server.KEY, "ODDSPAPI_HOST": url}
    try:
        st.request_count = 5  # 5 left, a scan needs 6 odds + 1 markets + 1 names
        rc, out = run(cfg_path, "scan", env=env)
        check("scan refuses when the month's budget can't cover it", rc == 2 and "Skipping scan" in out, out)
        check("refusal spent nothing", st.request_count == 5)
        st.request_count = 10
        api = OddsPapi(mock_server.KEY, host=url)
        try:
            api.markets()
            check("quota exhaustion raises QuotaExhausted", False)
        except QuotaExhausted:
            check("quota exhaustion raises QuotaExhausted", True)
        rc, out = run(cfg_path, "scan", "--max-requests", "3", env=env)
        check("exhausted quota stops cleanly", rc != 0 or "Skipping" in out)
    finally:
        srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


ML, TOT = mock_server.ML, mock_server.TOT

def test_line_moves():
    print("line moves (book behind the sharp line)")
    from datetime import datetime, timedelta, timezone
    from engine import Quote, fair_lines, find_flags
    now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
    iso = lambda d: d.isoformat().replace("+00:00", "Z")
    start = iso(now + timedelta(hours=5))
    fixtures = {"F": {"start_time": start}}
    markets = {101: {"player_prop": False, "outcomes": {1: "1", 2: "2"}, "type": "moneyline"}}
    def quotes(dk_changed, pin_changed):
        return {"pinnacle": {"F": {101: {1: {"0": Quote(1.80, changed_at=iso(pin_changed), max_stake=5000)},
                                          2: {"0": Quote(2.10, changed_at=iso(pin_changed), max_stake=5000)}}}},
                "draftkings": {"F": {101: {1: {"0": Quote(1.95, changed_at=iso(dk_changed))},
                                            2: {"0": Quote(1.87, changed_at=iso(dk_changed))}}}}}
    cfg = {"target_books": ["draftkings"], "min_edge": 0.01}
    q = quotes(now - timedelta(minutes=45), now - timedelta(minutes=20))
    fair = fair_lines(q, markets, ["pinnacle"])
    p1 = fair[("F", 101, "0")].probs[0]
    f1 = [f for f in find_flags(q, fair, fixtures, cfg, now, prev_fair={("F", 101, 1, "0"): p1 - 0.03}) if f.outcome_id == 1]
    check("flags a bet when the sharp book moved toward it after the book's last update",
          f1 and "hasn't changed its price in 45 minutes" in f1[0].lag_note, f1 and f1[0].lag_note)
    f2 = [f for f in find_flags(q, fair, fixtures, cfg, now, prev_fair={("F", 101, 1, "0"): p1 + 0.03}) if f.outcome_id == 1]
    check("no line-move flag when the sharp book moved away from the bet", f2 and not f2[0].lag_note)
    q3 = quotes(now - timedelta(minutes=5), now - timedelta(minutes=20))
    f3 = [f for f in find_flags(q3, fair_lines(q3, markets, ["pinnacle"]), fixtures, cfg, now,
                                prev_fair={("F", 101, 1, "0"): p1 - 0.03}) if f.outcome_id == 1]
    check("no line-move flag when the book updated after the sharp move", f3 and not f3[0].lag_note)
    f4 = [f for f in find_flags(q, fair, fixtures, cfg, now) if f.outcome_id == 1]
    check("no line-move flag without a previous scan to compare", f4 and not f4[0].lag_note)
    q5 = quotes(now - timedelta(hours=2), now - timedelta(minutes=20))
    f5 = [f for f in find_flags(q5, fair_lines(q5, markets, ["pinnacle"]), fixtures, cfg, now,
                                prev_fair={("F", 101, 1, "0"): p1 - 0.03}) if f.outcome_id == 1]
    check("a book price 2 hours old with the sharp line moved since is 'probably gone', not a line move",
          f5 and f5[0].gone_note and not f5[0].lag_note and f5[0].suspicious, f5 and (f5[0].gone_note, f5[0].lag_note))
    f6 = [f for f in find_flags(q5, fair_lines(q5, markets, ["pinnacle"]), fixtures, {**cfg, "stale_minutes": 180}, now,
                                prev_fair={("F", 101, 1, "0"): p1 - 0.03}) if f.outcome_id == 1]
    check("the 'probably gone' window follows stale_minutes", f6 and not f6[0].gone_note and f6[0].lag_note)
    check("each flag records how old the book's price was", f1 and abs(f1[0].price_age_min - 45) < 0.01,
          f1 and f1[0].price_age_min)
    w = f1[0].worst_price if f1 else None
    check("'ok to' price keeps a 1% edge and is below the quoted price",
          w and abs(f1[0].fair_p * w - 1.01) < 1e-9 and w < f1[0].quoted_price, w)
    from engine import feed_freshness
    ff = feed_freshness(q5, now)
    check("feed freshness reports minutes since each book's newest price change",
          abs(ff["draftkings"] - 120) < 0.01 and abs(ff["pinnacle"] - 20) < 0.01, ff)


def test_same_day():
    print("same-day filter and small-bankroll stakes")
    from datetime import datetime, timezone
    import engine, ev_math as em
    now = datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)          # 5 pm ET Sunday
    cfg = {"same_day_only": True, "timezone": "America/New_York"}
    tonight = datetime(2026, 12, 14, 1, 15, tzinfo=timezone.utc)      # 8:15 pm ET same day
    tomorrow = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)     # 1 pm ET next day
    check("a game tonight (after midnight UTC) counts as today", engine.on_today(tonight, now, cfg))
    check("a game tomorrow is left out", not engine.on_today(tomorrow, now, cfg))
    check("with the filter off, tomorrow counts", engine.on_today(tomorrow, now, {}))
    st = em.suggested_stake(0.53, 1.95, 100, 0.25, 0.02, round_to=0.5)
    check("a $100 bankroll gets a half-dollar stake instead of $0", st == 0.5, st)


def test_second_opinion():
    print("second-opinion sharp book")
    from engine import Flag, FairLine, apply_second_opinion
    import dataclasses
    base = dict(fixture_id="F", market_id=101, outcome_id=1, player_key="0", book="draftkings",
                price=2.10, quoted_price=2.10, fair_p=0.50, edge=0.05, stake=1.0, start="", live=False,
                sharp_books=["pinnacle"], sharp_vig=0.03, sharp_limit=1000, suspicious=False)
    names = {f.name for f in dataclasses.fields(Flag)}
    mk = lambda: Flag(**{k: v for k, v in base.items() if k in names})
    agree = {("F", 101, "0"): FairLine("F", 101, "0", [1, 2], [0.49, 0.51], ["circasports"], 0.04, None)}
    disagree = {("F", 101, "0"): FairLine("F", 101, "0", [1, 2], [0.46, 0.54], ["circasports"], 0.04, None)}
    even = {("F", 101, "0"): FairLine("F", 101, "0", [1, 2], [0.475, 0.525], ["circasports"], 0.04, None)}
    a, d, n, e = mk(), mk(), mk(), mk()
    apply_second_opinion([a], agree, "circasports")
    apply_second_opinion([d], disagree, "circasports")
    apply_second_opinion([e], even, "circasports")
    check("about even at the second book's price (within 1%): neutral, not disputed", e.confirm == "neutral", e.confirm_note)
    apply_second_opinion([n], {}, "circasports")
    check("still +EV at the second book's price: confirmed", a.confirm == "confirmed", a.confirm_note)
    check("not +EV at the second book's price: disputed", d.confirm == "disputed", d.confirm_note)
    check("second book doesn't price it: unchanged", n.confirm == "")
    import report
    T = report.confidence_tier
    check("strict Pinnacle checks + Circa confirms: super", T(0.03, 1000, "0", {}, "confirmed") == "super")
    check("strict Pinnacle checks alone: high", T(0.03, 1000, "0", {}, None) == "high")
    check("7% Pinnacle prop margin, $190 limit, Circa confirms: high", T(0.069, 190, "P", {}, "confirmed") == "high")
    check("7% Pinnacle prop margin without Circa: low", T(0.069, 190, "P", {}, None) == "low")
    check("over 8% margin stays low even if Circa confirms", T(0.09, 1000, "P", {}, "confirmed") == "low")
    check("a disputed bet counts as low confidence",
          report.low_confidence(0.03, 1000, "0", {}, "disputed") and not report.low_confidence(0.03, 1000, "0", {}, "confirmed"))


def test_fanduel_links():
    from engine import fix_link
    u = fix_link("https://sportsbook.fanduel.com/addToBetslip?marketId=734.203776842&selectionId=4399086")
    from engine import pick_link, Quote
    qq = Quote(price=2.0, active=True, betslip="https://sportsbook.fanduel.com/addToBetslip?x", link="/basketball/nba/a-b-123")
    check("event_link_books send FanDuel to the game page",
          pick_link("fanduel", qq, {"event_link_books": ["fanduel"]}) == "https://sportsbook.fanduel.com/basketball/nba/a-b-123")
    check("other books keep bet-slip links", pick_link("draftkings", qq, {"event_link_books": ["fanduel"]}) == qq.betslip)
    check("old FanDuel bet-slip links fall back to the FanDuel home page", u == "https://sportsbook.fanduel.com/", u)


if __name__ == "__main__":
    test_math()
    test_engine_parsing()
    test_arbs()
    test_kalshi_fee_in_flags()
    test_links_and_stale()
    test_grouping()
    test_end_to_end()
    test_budget_guard()
    test_line_moves()
    test_same_day()
    test_second_opinion()
    test_fanduel_links()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("Failed: " + "; ".join(FAILED))
    sys.exit(1 if FAILED else 0)
