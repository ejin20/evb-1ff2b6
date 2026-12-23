#!/usr/bin/env python3
"""+EV research scanner. Finds sportsbook prices that beat a de-vigged sharp price,
logs them, grades them against the closing line, and writes an HTML board.

It never places bets.

  python evscan.py discover            # find league IDs, check books, write config.json  (~5 requests)
  python evscan.py plan                # what one scan costs and how many your quota allows
  python evscan.py scan --open         # one scan, then open the board
  python evscan.py scan --every 180    # keep scanning every 3 hours while the budget allows
  python evscan.py grade               # closing-line grading (free endpoint)
  python evscan.py report --open       # rebuild the board from the database
  python evscan.py export              # flags.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import pathlib
import sys
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import alerts
import engine
import ev_math as em
import report
import tracker
from oddspapi import ApiError, BudgetExceeded, OddsPapi, QuotaExhausted, find_subscription_usage
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = {
    "api_key": "",
    "leagues": [],
    "sharp_books": ["pinnacle"],
    "confirm_books": [],
    "confirm_dispute_edge": -0.01,
    "confirmed_max_sharp_vig": 0.08,   # Pinnacle margin allowed when Circa confirms (else the strict caps)
    "confirmed_min_sharp_limit": 150,  # a second-opinion book disputes a bet only if it's below this edge there           # second-opinion sharp books: confirm or dispute flags, never averaged in
    "target_books": ["draftkings", "fanduel", "betmgm", "caesars", "fanatics"],
    "devig_method": "multiplicative",
    "min_edge": 0.02,
    "suspicious_edge": 0.10,
    "min_decimal_odds": 1.2,
    "max_decimal_odds": 6.0,
    "hours_ahead": 48,
    "same_day_only": False,        # True: only games starting today (in "timezone")
    "timezone": "America/New_York",
    "min_minutes_before_start": 5,
    "stale_hours": 6,
    "stale_minutes": 60,           # older book price + sharp moved since = probably gone
    "worst_price_edge": 0.01,      # "still +EV down to" price keeps at least this edge
    "feed_behind_minutes": 20,     # warn when a book's newest price change is older than this
    "lag_min_move": 0.01,
    "min_sharp_books": 1,
    "max_sharp_vig": 0.10,
    "low_sharp_limit": 500,
    "reliable_sharp_vig": 0.045,
    "min_arb_profit": 0.0,
    "suspicious_arb": 0.05,
    "arb_total_stake": 100,
    "arb_hours_ahead": 168,
    "ntfy_topic": "",
    "board_url": "",
    "ntfy_server": "https://ntfy.sh",
    "alert_min_edge": 0.02,
    "alert_low_confidence": False,
    "bonus_amount": 25,
    "likely_min_prob": 0.55,
    "likely_max_prob": 0.93,
    "promo_min_decimal": 1.2,
    "promo_max_decimal": 11.0,
    "include_player_props": True,
    "prop_reliable_sharp_vig": 0.065,
    "prop_low_sharp_limit": 250,
    "alert_props": False,
    "bankroll": 1000,
    "stake_round": 1.0,            # round suggested stakes down to this many dollars (0.5 suits small bankrolls)
    "kelly_multiplier": 0.25,
    "max_stake_pct": 0.02,
    "fees": {"kalshi": {"type": "kalshi_taker", "rate": 0.07}},
    "monthly_request_budget": 250,
    "request_reserve": 10,
    "metadata_refresh_days": 7,
    "grade_max_fixtures": 60,
    "db_path": "ev_data/ev.sqlite",
    "board_path": "ev_data/board.html",
}
WANTED_LEAGUES = [  # (sport name contains, tournament name test, label) used by discover
    ("american football", lambda n: n.strip().upper() == "NFL", "NFL"),
    ("basketball", lambda n: n.strip().upper() == "NBA", "NBA"),
    ("basketball", lambda n: "NCAA" in n.upper() and "WOMEN" not in n.upper(), "NCAAB"),
]


# ====================================================================== setup
def load_config(path: str) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))
    cfg["api_key"] = os.environ.get("ODDSPAPI_KEY") or cfg.get("api_key", "")
    # cloud runs keep these in secrets, not in the (public) config file
    if os.environ.get("NTFY_TOPIC"):
        cfg["ntfy_topic"] = os.environ["NTFY_TOPIC"]
    if os.environ.get("BOARD_URL"):
        cfg["board_url"] = os.environ["BOARD_URL"]
    if os.environ.get("SCAN_URL"):
        cfg["scan_url"] = os.environ["SCAN_URL"]
    for k in ("db_path", "board_path"):
        cfg[k] = cfg[k].replace("\\", os.sep).replace("/", os.sep)  # config written on Windows works on Linux
        if not os.path.isabs(cfg[k]):
            cfg[k] = os.path.join(os.path.dirname(os.path.abspath(path)), cfg[k])
    os.makedirs(os.path.dirname(cfg["db_path"]), exist_ok=True)
    return cfg


def save_config(path: str, cfg: Dict[str, Any]) -> None:
    out = {k: v for k, v in cfg.items() if k in DEFAULT_CONFIG}
    base = os.path.dirname(os.path.abspath(path))
    for k in ("db_path", "board_path"):
        if os.path.isabs(out[k]) and out[k].startswith(base):
            out[k] = os.path.relpath(out[k], base)
    if os.environ.get("ODDSPAPI_KEY") and out.get("api_key") == os.environ["ODDSPAPI_KEY"]:
        out["api_key"] = ""  # don't copy an env key into the file
    if os.environ.get("NTFY_TOPIC") and out.get("ntfy_topic") == os.environ["NTFY_TOPIC"]:
        out["ntfy_topic"] = ""
    with open(path, "w") as f:
        json.dump(out, f, indent=2)


class Budget:
    """Tracks requests against the monthly allowance and a per-run cap."""

    def __init__(self, store: Store, cfg: Dict[str, Any], run_cap: Optional[int] = None):
        self.store, self.cfg, self.run_cap = store, cfg, run_cap
        self.run_used = 0
        self.server_used: Optional[int] = None
        self.server_limit: Optional[int] = None

    def refresh_from_server(self, api: OddsPapi) -> None:
        try:
            u = find_subscription_usage(api.account())
        except ApiError as e:
            print(f"  (could not read account usage: {e}; using the local count)")
            return
        if u:
            self.server_used, self.server_limit = u["used"], u["limit"]

    @property
    def limit(self) -> int:
        cfg_limit = int(self.cfg["monthly_request_budget"])
        return min(cfg_limit, self.server_limit) if self.server_limit else cfg_limit

    @property
    def used(self) -> int:
        local = self.store.requests_this_month()
        return max(local, self.server_used + self.run_used) if self.server_used is not None else local

    def remaining(self) -> int:
        return self.limit - int(self.cfg["request_reserve"]) - self.used

    def allow(self, path: str) -> bool:
        if self.run_cap is not None and self.run_used >= self.run_cap:
            return False
        return self.remaining() > 0

    def on_spent(self, path: str) -> None:
        self.run_used += 1
        self.store.log_request(path)


def make_api(cfg: Dict[str, Any], store: Store, budget: Budget) -> OddsPapi:
    return OddsPapi(cfg["api_key"], on_billable=budget.on_spent, allow_billable=budget.allow)


def chunks(xs: List[Any], n: int) -> List[List[Any]]:
    return [xs[i:i + n] for i in range(0, len(xs), n)]


# ====================================================================== metadata
def get_markets(api: OddsPapi, store: Store, cfg: Dict[str, Any], force: bool = False) -> Dict[int, Dict]:
    max_age = None if not force else 0
    raw = store.kv_get("markets", max_age_s=float(cfg["metadata_refresh_days"]) * 86400 if not force else 0)
    if raw is None:
        raw = api.markets()
        store.kv_set("markets", raw)
    return engine.parse_markets(raw)


def get_participants(api: OddsPapi, store: Store, cfg: Dict[str, Any], sport_id: int,
                     need_ids: set) -> Dict[str, str]:
    key = f"participants:{sport_id}"
    names = store.kv_get(key, max_age_s=float(cfg["metadata_refresh_days"]) * 86400)
    missing = names is None or any(str(i) not in names for i in need_ids if i is not None)
    if missing and not store.kv_get(key + ":tried", max_age_s=6 * 3600):
        store.kv_set(key + ":tried", True)
        try:
            names = api.participants(sport_id) or {}
            store.kv_set(key, names)
        except (ApiError, BudgetExceeded) as e:
            print(f"  could not refresh team names for sport {sport_id}: {e}")
    return names or store.kv_get(key) or {}


def metadata_cost(store: Store, cfg: Dict[str, Any]) -> int:
    age = float(cfg["metadata_refresh_days"]) * 86400
    cost = 0 if store.kv_get("markets", max_age_s=age) is not None else 1
    sports = {lg.get("sport_id") for lg in cfg["leagues"]}
    cost += sum(1 for s in sports if store.kv_get(f"participants:{s}", max_age_s=age) is None)
    return cost


def scan_cost(cfg: Dict[str, Any]) -> int:
    n_chunks = math.ceil(len(cfg["leagues"]) / 3)
    books = list(dict.fromkeys(cfg["sharp_books"] + cfg.get("confirm_books", []) + cfg["target_books"]))
    return n_chunks * len(books)


# ====================================================================== commands
def cmd_discover(args, cfg, store) -> None:
    budget = Budget(store, cfg)
    api = make_api(cfg, store, budget)
    budget.refresh_from_server(api)
    print(f"Requests used this month: {budget.used} of {budget.limit}")
    acct = None
    try:
        acct = find_subscription_usage(api.account())
    except ApiError:
        pass

    sports = api.sports() or []
    found: List[Dict[str, Any]] = []
    for want_sport, test, label in WANTED_LEAGUES:
        sport = next((s for s in sports if want_sport in str(s.get("sportName", "")).lower()), None)
        if not sport:
            print(f"  ! no sport matching '{want_sport}'")
            continue
        sid = int(sport["sportId"])
        cache_key = f"tournaments:{sid}"
        tours = store.kv_get(cache_key, max_age_s=86400)
        if tours is None:
            tours = api.tournaments(sid) or []
            store.kv_set(cache_key, tours)
        cands = [t for t in tours if test(str(t.get("tournamentName", "")))]
        cands.sort(key=lambda t: -(int(t.get("futureFixtures") or 0) + int(t.get("upcomingFixtures") or 0)))
        if args.verbose or not cands:
            print(f"\n  {sport.get('sportName')} (sportId {sid}) tournaments:")
            for t in tours[:60]:
                print(f"    {t.get('tournamentId'):>7}  {t.get('categoryName', '')} / {t.get('tournamentName')}"
                      f"  ({t.get('upcomingFixtures', 0)} <24h, {t.get('futureFixtures', 0)} later)")
        if cands:
            t = cands[0]
            found.append({"name": label, "sport_id": sid, "tournament_id": int(t["tournamentId"]),
                          "source_name": f"{t.get('categoryName', '')} / {t.get('tournamentName')}"})
            print(f"  {label}: tournamentId {t['tournamentId']} ({t.get('categoryName', '')} / {t.get('tournamentName')})")
        else:
            print(f"  ! {label}: no tournament matched; pick one from the list above and add it to config.json")

    books = api.bookmakers() or []
    slugs = {b.get("slug") for b in books}
    for b in cfg["sharp_books"] + cfg["target_books"]:
        if b not in slugs:
            print(f"  ! bookmaker slug '{b}' not found in /v4/bookmakers")
    if acct and acct.get("bookmakers"):
        missing = [b for b in cfg["sharp_books"] + cfg["target_books"] if b not in acct["bookmakers"]]
        if missing:
            print(f"  ! your plan does not list these books: {', '.join(missing)}")
    get_markets(api, store, cfg, force=True)

    if found and (args.save or not cfg["leagues"]):
        cfg["leagues"] = found
        save_config(args.config, cfg)
        print(f"\nSaved {len(found)} leagues to {args.config}.")
    print(f"This run used {budget.run_used} requests. One scan will cost {scan_cost(cfg)}.")


def cmd_plan(args, cfg, store) -> None:
    budget = Budget(store, cfg)
    if cfg.get("api_key"):
        try:
            budget.refresh_from_server(make_api(cfg, store, budget))
        except SystemExit:
            pass
    cost = scan_cost(cfg) + metadata_cost(store, cfg)
    now = datetime.now(timezone.utc)
    nxt = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    days_left = max(1, (nxt - now).days)
    rem = budget.remaining()
    scans = rem // max(1, scan_cost(cfg))
    print(f"Leagues: {', '.join(l['name'] for l in cfg['leagues']) or '(none: run discover)'}")
    print(f"Books:   sharp {cfg['sharp_books']}, targets {cfg['target_books']}")
    print(f"One scan costs {scan_cost(cfg)} requests (+{metadata_cost(store, cfg)} metadata refresh now).")
    print(f"Used {budget.used} of {budget.limit} this month, keeping {cfg['request_reserve']} in reserve.")
    print(f"That leaves room for about {scans} scans over the next {days_left} days "
          f"(~{scans / days_left:.1f} per day). Grading is free.")
    if scans / days_left < 1:
        print("Tip: fewer target books or leagues makes each scan cheaper.")


def cmd_scan(args, cfg, store) -> int:
    if not cfg["leagues"]:
        raise SystemExit("No leagues configured. Run: python evscan.py discover")
    budget = Budget(store, cfg, run_cap=args.max_requests)
    api = make_api(cfg, store, budget)
    budget.refresh_from_server(api)
    need = scan_cost(cfg) + metadata_cost(store, cfg)
    if budget.remaining() < need:
        print(f"Skipping scan: needs {need} requests, {budget.remaining()} left this month after the reserve.")
        return 2
    now = datetime.now(timezone.utc)
    ts = time.time()
    scan_id = store.new_scan(ts)
    print(f"[{now.astimezone():%a %H:%M}] scan #{scan_id}: {len(cfg['leagues'])} leagues x "
          f"{len(set(cfg['sharp_books'] + cfg.get('confirm_books', []) + cfg['target_books']))} books ({need} requests)")
    markets = get_markets(api, store, cfg)
    league_of = {int(l["tournament_id"]): l["name"] for l in cfg["leagues"]}
    tour_ids = list(league_of)
    books = list(dict.fromkeys(cfg["sharp_books"] + cfg.get("confirm_books", []) + cfg["target_books"]))
    quotes: Dict[str, Dict] = {}
    fixtures: Dict[str, Dict] = {}
    errors = []
    for book in books:
        for group in chunks(tour_ids, 3):
            try:
                payload = api.odds_by_tournaments(book, group)
            except QuotaExhausted as e:
                errors.append(str(e))
                print(f"  quota exhausted: {e}")
                break
            except BudgetExceeded as e:
                errors.append(str(e))
                print(f"  stopped: {e}")
                break
            except ApiError as e:
                errors.append(f"{book}: {e}")
                print(f"  {book} {group}: {e}")
                continue
            fx, q = engine.parse_odds_payload(payload, book)
            for fid, meta in fx.items():
                fixtures.setdefault(fid, meta)
            for fid, mk in q.items():
                quotes.setdefault(book, {})[fid] = mk
    # team names
    by_sport: Dict[int, set] = {}
    for f in fixtures.values():
        by_sport.setdefault(f["sport_id"], set()).update({f["p1_id"], f["p2_id"]})
    for sid, ids in by_sport.items():
        if sid is None:
            continue
        names = get_participants(api, store, cfg, sid, ids)
        for f in fixtures.values():
            if f["sport_id"] == sid:
                f["p1_name"] = f["p1_name"] or names.get(str(f["p1_id"]))
                f["p2_name"] = f["p2_name"] or names.get(str(f["p2_id"]))
    for f in fixtures.values():
        store.upsert_fixture({**f, "league": league_of.get(f["tournament_id"]), "updated_ts": ts})

    fair = engine.fair_lines(quotes, markets, cfg["sharp_books"], cfg["devig_method"],
                             float(cfg["max_sharp_vig"]), bool(cfg["include_player_props"]))
    flags = engine.find_flags(quotes, fair, fixtures, cfg, now, prev_fair=store.last_fair())
    store._last_quotes = quotes
    feeds = engine.feed_freshness(quotes, now)
    behind = float(cfg.get("feed_behind_minutes", 20))
    store.kv_set("feed_age", {"ts": ts, "behind_minutes": behind, "books": feeds})
    print("  feed freshness (newest price change in each book's feed): " + ", ".join(
        f"{b} {'no timestamps' if m is None else f'{m:.0f} min ago'}"
        + (" ** BEHIND **" if m is not None and m > behind else "") for b, m in feeds.items()))
    print(f"  probably gone (book price over {cfg.get('stale_minutes', 60)} min old and the sharp line moved since): "
          f"{sum(1 for f in flags if f.gone_note)} of {len(flags)} flags")
    for cb in cfg.get("confirm_books", []):
        second = engine.fair_lines(quotes, markets, [cb], cfg["devig_method"],
                                   float(cfg["max_sharp_vig"]), bool(cfg["include_player_props"]))
        engine.apply_second_opinion([f for f in flags if not f.confirm], second, cb,
                                    dispute_below=float(cfg.get("confirm_dispute_edge", -0.01)))
    for f in fixtures.values():
        f["league"] = league_of.get(f["tournament_id"])
    arbs = engine.find_arbs(quotes, markets, fixtures, cfg, now)
    store.kv_set("arbs", engine.arb_rows(arbs, markets, fixtures, ts))

    # persist prices only for markets we could price fairly (keeps the database small)
    price_rows = []
    for book, fx_map in quotes.items():
        for fid, mk in fx_map.items():
            for mid, outs in mk.items():
                for oid, players in outs.items():
                    for pk, q in players.items():
                        if (fid, mid, pk) in fair:
                            price_rows.append((scan_id, ts, fid, book, mid, oid, pk, q.price, q.max_stake,
                                               int(q.active), None if q.main_line is None else int(q.main_line),
                                               q.changed_at))
    store.add_prices(price_rows)
    # player names, so the boost checker can label props that weren't flagged
    names = {}
    for fx_map in quotes.values():
        for mk in fx_map.values():
            for outs in mk.values():
                for players in outs.values():
                    for pk, q in players.items():
                        if pk != "0" and q.player_name:
                            names[str(pk)] = q.player_name
    old_names = store.kv_get("player_names") or {}
    store.kv_set("player_names", names if len(old_names) > 20000 else {**old_names, **names})
    store.add_fair((scan_id, ts, fl.fixture_id, fl.market_id, oid, fl.player_key, p, len(fl.sharp_books), fl.sharp_vig)
                   for fl in fair.values() for oid, p in zip(fl.outcome_ids, fl.probs))
    store.clear_live()
    for f in flags:
        meta = markets.get(f.market_id) or {}
        q = quotes[f.book][f.fixture_id][f.market_id][f.outcome_id][f.player_key]
        store.upsert_flag({
            "fixture_id": f.fixture_id, "market_id": f.market_id, "outcome_id": f.outcome_id,
            "player_key": f.player_key, "book": f.book, "market_name": meta.get("name", f"Market {f.market_id}"),
            "outcome_name": (meta.get("outcomes") or {}).get(f.outcome_id, str(f.outcome_id)),
            "market_type": meta.get("type"), "handicap": meta.get("handicap"), "period": meta.get("period"),
            "player_name": q.player_name, "ts": ts, "price": f.price, "fair_p": f.fair_p, "edge": f.edge,
            "stake": f.stake, "sharp_books": ",".join(f.sharp_books), "sharp_vig": f.sharp_vig,
            "sharp_limit": f.sharp_limit, "suspicious": int(f.suspicious), "betslip": f.link,
            "lag_note": f.lag_note, "confirm": f.confirm, "confirm_note": f.confirm_note,
            "price_age_min": f.price_age_min, "worst_price": f.worst_price, "gone_note": f.gone_note})
    store.commit()
    store.finish_scan(scan_id, requests=budget.run_used, fixtures=len(fixtures), prices=len(price_rows),
                      flags=len(flags), note="; ".join(errors)[:500] or None)
    n_fair = len(fair)
    def low_conf(f):
        return report.low_confidence(f.sharp_vig, f.sharp_limit, f.player_key, cfg, f.confirm)
    good = [f for f in flags if not f.suspicious and not low_conf(f)]
    seen, good_bets = set(), []          # flags are sorted by edge, so the first per side is the best
    for f in good:
        meta = markets.get(f.market_id) or {}
        k = (f.fixture_id, meta.get("type"), meta.get("period"), f.player_key,
             (meta.get("outcomes") or {}).get(f.outcome_id))
        if k not in seen:
            seen.add(k)
            good_bets.append(f)
    print(f"  {len(fixtures)} games, {n_fair} sharp markets priced, {len(flags)} flags: "
          f"{len(good_bets)} high-confidence bets ({len(good)} incl. duplicate books/lines), {sum(1 for f in flags if low_conf(f) and not f.suspicious)} low-confidence, "
          f"{sum(1 for f in flags if f.suspicious)} suspicious"
          f"{'' if not cfg.get('include_player_props') else f' ({sum(1 for f in good_bets if f.player_key != chr(48))} high-confidence player props)'}"
          f". Used {budget.run_used} requests; "
          f"{budget.remaining()} left this month.")
    if cfg.get("confirm_books"):
        sharp_ok = [f for f in flags if not f.suspicious
                    and not report.low_confidence(f.sharp_vig, f.sharp_limit, f.player_key, cfg)]
        cnt = {k: sum(1 for f in sharp_ok if f.confirm == k) for k in ("confirmed", "neutral", "disputed", "")}
        print(f"  second opinion ({', '.join(cfg['confirm_books'])}) on {len(sharp_ok)} bets that pass Pinnacle's checks: "
              f"{cnt['confirmed']} confirmed, {cnt['neutral']} about even, {cnt['disputed']} disputed "
              f"(moved to low confidence), {cnt['']} not priced")
    tier = lambda f: report.confidence_tier(f.sharp_vig, f.sharp_limit, f.player_key, cfg, f.confirm)
    print(f"  super high confidence (strict Pinnacle checks + Circa confirms): "
          f"{sum(1 for f in good_bets if tier(f) == 'super')} of the {len(good_bets)} high-confidence bets")
    good_bets.sort(key=lambda f: (tier(f) != "super", -f.edge))
    if not fair and fixtures:
        print("  ! no sharp markets could be priced: check sharp_books and that the sharp book covers these leagues")
    for f in good_bets[:5]:
        fx = fixtures.get(f.fixture_id, {})
        print(f"    {f.edge:+.1%}  {f.book:<10} {em.fmt_american(f.price):>5}  fair {em.fmt_american(1 / f.fair_p):>5}"
              f"  {bet_text(f, markets.get(f.market_id) or {}, fx, names.get(str(f.player_key)))}"
              f"  ({fx.get('p1_name') or fx.get('p1_id')} v {fx.get('p2_name') or fx.get('p2_id')})"
              + (f"  (price {f.price_age_min:.0f} min old" if f.price_age_min is not None else "  (")
              + (f", still +EV down to {em.fmt_american(f.worst_price)})" if f.worst_price else ")")
              + ("  [BOOK BEHIND: sharp line moved]" if f.lag_note else "")
              + ("  [SUPER HIGH CONFIDENCE]" if tier(f) == "super" else
                 "  [CONFIRMED by 2 sharp books]" if f.confirm == "confirmed" else ""))
    to_alert = good_bets if not cfg.get("alert_low_confidence") else [f for f in flags if not f.suspicious]
    if not cfg.get("alert_props"):
        to_alert = [f for f in to_alert if f.player_key == "0"]   # props stay off alerts until they prove out
    send_alerts(cfg, store, ts, to_alert, markets)
    clean_arbs = [a for a in arbs if not a.warnings]
    soft = report.book_softness(store, cfg, scan_id)
    if soft:
        print("  how each book compares with the fair price (median, after fees):  " +
              "  ".join(f"{d['book']} {d['median']:+.1%}" for d in soft))
    if "kalshi" in cfg["target_books"] and not quotes.get("kalshi"):
        print("  ! no Kalshi prices came back: check that your OddsPapi plan includes Kalshi")
    if len(cfg["target_books"]) >= 2:
        print(f"  arbitrage: {len(arbs)} found ({len(clean_arbs)} without warnings)")
    for a in (arbs[:3] if len(cfg["target_books"]) >= 2 else []):
        fx = fixtures.get(a.fixture_id, {})
        legs = " + ".join(f"{b} {em.fmt_american(qp)}" for _, b, _, qp in a.legs)
        print(f"    {a.profit:+.2%}  {fx.get('p1_name')} v {fx.get('p2_name')}  "
              f"[{(markets.get(a.market_id) or {}).get('name')}]  {legs}")
    if args.grade:
        cmd_grade(args, cfg, store, quiet=True)
    path = report.build(store, cfg, cfg["board_path"])
    print(f"  board: {path}")
    if args.open:
        webbrowser.open(pathlib.Path(path).resolve().as_uri())
    return 0


def send_alerts(cfg, store, ts: float, bets, markets) -> None:
    """Phone alert for each bet first seen in this scan (one per side, best first)."""
    if not cfg.get("ntfy_topic"):
        return
    min_edge = float(cfg.get("alert_min_edge", 0.02))
    seen, rows = set(), []
    for f in bets:
        if f.edge < min_edge:
            continue
        meta = markets.get(f.market_id) or {}
        k = (f.fixture_id, meta.get("type"), meta.get("period"), f.player_key,
             (meta.get("outcomes") or {}).get(f.outcome_id))
        if k in seen:
            continue
        seen.add(k)
        r = store.db.execute("""SELECT fl.*, fx.p1_name, fx.p2_name, fx.p1_id, fx.p2_id,
                   COALESCE(fx.true_start_time, fx.start_time) AS start FROM flags fl JOIN fixtures fx USING(fixture_id)
                   WHERE fl.fixture_id=? AND fl.market_id=? AND fl.outcome_id=? AND fl.player_key=? AND fl.book=?""",
                             (f.fixture_id, f.market_id, f.outcome_id, f.player_key, f.book)).fetchone()
        if r is not None and abs(r["first_ts"] - ts) < 1e-6:   # new this scan, not an old flag still live
            d = dict(r)
            d["tier"] = report.confidence_tier(d["sharp_vig"], d["sharp_limit"], d["player_key"], cfg, d.get("confirm"))
            rows.append(d)
    if not rows:
        print("  phone alerts: no new bets to send")
        return
    errs = alerts.notify_new_bets(cfg, rows)
    print(f"  phone alerts: {'failed (' + errs[0] + ')' if errs else f'sent {min(len(rows), 6)} new bet(s)'}")


def bet_text(f, meta: Dict[str, Any], fx: Dict[str, Any], player_name: Optional[str] = None) -> str:
    """Same wording as the board, with the player's name and line on props."""
    from labels import bet_label
    return bet_label({"market_type": meta.get("type"), "period": meta.get("period"),
                      "handicap": meta.get("handicap"), "market_name": meta.get("name"),
                      "outcome_name": (meta.get("outcomes") or {}).get(f.outcome_id, f.outcome_id),
                      "player_key": f.player_key, "player_name": player_name or getattr(f, "player_name", None),
                      "p1_name": fx.get("p1_name"), "p2_name": fx.get("p2_name")})


def _bet_core(f, meta, fx, mt, o, h, name) -> str:
    if mt.startswith("teamtotals"):
        return f"{fx.get('p1_name') if mt.endswith('team1') else fx.get('p2_name')} team total {o} {h}"
    if mt == "totals":
        return f"game total {o} {h}"
    if mt == "spreads" and h is not None:
        v = -float(h) if o == "2" else float(h)
        return f"{name(o)} {v:+g} (confirm sign)"
    return f"{name(o)} [{meta.get('name', f.market_id)}]"


def cmd_scan_loop(args, cfg, store) -> None:
    if not args.every:
        sys.exit(cmd_scan(args, cfg, store) or 0)
    opened = False
    while True:
        rc = cmd_scan(args, cfg, store)
        if args.open and not opened:
            opened, args.open = True, False
        if rc == 2:
            print("Budget exhausted for this month; stopping. Grading still works.")
            return
        nxt = datetime.now().astimezone() + timedelta(minutes=args.every)
        print(f"  next scan at {nxt:%a %H:%M} (Ctrl-C to stop)")
        try:
            time.sleep(args.every * 60)
        except KeyboardInterrupt:
            return


def cmd_grade(args, cfg, store, quiet: bool = False) -> None:
    now = datetime.now(timezone.utc)
    rows = store.ungraded_started(now.strftime("%Y-%m-%dT%H:%M:%S"))
    if not rows:
        if not quiet:
            print("Nothing to grade yet (graded flags appear after their games start).")
        return
    budget = Budget(store, cfg)
    api = make_api(cfg, store, budget)
    try:
        markets = get_markets(api, store, cfg)
    except (ApiError, BudgetExceeded):
        markets = engine.parse_markets(store.kv_get("markets") or [])
    by_fx: Dict[str, List[Any]] = {}
    for r in rows:
        by_fx.setdefault(r["fixture_id"], []).append(r)
    limit = int(args.max_fixtures or cfg["grade_max_fixtures"])
    sharp = cfg["sharp_books"][:3]
    done = 0
    for i, (fid, frows) in enumerate(by_fx.items()):
        if i >= limit:
            print(f"  {len(by_fx) - limit} more games left to grade; run grade again.")
            break
        start = engine.parse_iso(frows[0]["true_start_time"] or frows[0]["start_time"])
        try:
            hist = api.historical_odds(fid, sharp)
        except ApiError as e:
            if e.status == 404:
                for r in frows:
                    store.set_grade(r["flag_id"], None, None, "no history available")
                continue
            print(f"  {fid}: {e}")
            continue
        for r in frows:
            meta = markets.get(r["market_id"]) or {}
            outcome_ids = sorted(meta.get("outcomes") or {})
            if len(outcome_ids) < 2:
                outcome_ids = _outcome_ids_from_prices(store, fid, r["market_id"], r["player_key"])
            probs, note = engine.closing_fair(hist, r["market_id"], outcome_ids, r["player_key"], sharp, start,
                                              cfg["devig_method"], float(cfg["max_sharp_vig"]))
            if probs is None or r["outcome_id"] not in outcome_ids:
                store.set_grade(r["flag_id"], None, None, note)
                continue
            cp = probs[outcome_ids.index(r["outcome_id"])]
            store.set_grade(r["flag_id"], cp, em.ev_per_dollar(cp, r["first_price"]), note)
            done += 1
    print(f"  graded {done} flags against the closing line")


def _outcome_ids_from_prices(store: Store, fid: str, mid: int, pk: str) -> List[int]:
    rows = store.db.execute("SELECT DISTINCT outcome_id FROM fair WHERE fixture_id=? AND market_id=? AND player_key=?",
                            (fid, mid, pk)).fetchall()
    return sorted(r[0] for r in rows)


def print_confidence_check(store, cfg) -> None:
    """Why the live flags are low confidence: the sharp book's margin, its limit, or a dispute."""
    rows = [dict(r) for r in store.db.execute(
        "SELECT flag_id, player_key, sharp_vig, sharp_limit, confirm, last_edge, book, market_id FROM flags WHERE live=1")]
    if not rows:
        return
    why = {"margin": 0, "limit": 0, "disputed": 0, "ok": 0}
    for r in rows:
        prop = str(r["player_key"]) != "0"
        rv = float(cfg.get("prop_reliable_sharp_vig" if prop else "reliable_sharp_vig", 0.065 if prop else 0.045))
        ll = float(cfg.get("prop_low_sharp_limit" if prop else "low_sharp_limit", 250 if prop else 500))
        if r["confirm"] == "disputed":
            why["disputed"] += 1
        elif (r["sharp_vig"] or 0) > rv:
            why["margin"] += 1
        elif r["sharp_limit"] is not None and r["sharp_limit"] < ll:
            why["limit"] += 1
        else:
            why["ok"] += 1
    lims = sorted(r["sharp_limit"] for r in rows if r["sharp_limit"] is not None)
    vigs = sorted(r["sharp_vig"] or 0 for r in rows)
    med = lambda xs: xs[len(xs) // 2] if xs else None
    print(f"  confidence check on {len(rows)} live flags: {why['ok']} pass, {why['margin']} sharp margin too high, "
          f"{why['limit']} sharp limit too low, {why['disputed']} disputed")
    print(f"    sharp limits: min {lims[0] if lims else None}, median {med(lims)}, max {lims[-1] if lims else None}"
          f" ({len(rows) - len(lims)} missing); sharp margins: median {med(vigs):.1%}, max {vigs[-1]:.1%}")
    loose = [r for r in rows if r["confirm"] != "disputed" and (r["sharp_vig"] or 0) <= 0.08
             and not (r["sharp_limit"] is not None and r["sharp_limit"] < 150)]
    votes = {k: sum(1 for r in loose if (r["confirm"] or "") == k) for k in ("confirmed", "neutral", "")}
    print(f"    with Pinnacle margin up to 8%: {len(loose)} flags, Circa: {votes['confirmed']} confirmed, "
          f"{votes['neutral']} about even, {votes['']} not priced")
    for r in sorted((r for r in loose if r["confirm"] == "confirmed"), key=lambda r: -r["last_edge"])[:8]:
        print(f"      confirmed: {r['book']} edge {r['last_edge']:+.1%}, margin {r['sharp_vig']:.1%}, "
              f"limit {r['sharp_limit']}, {'prop' if str(r['player_key']) != '0' else 'game line'}, flag {r['flag_id']}")
    from labels import bet_label
    markets = engine.parse_markets(store.kv_get("markets") or [])
    names = store.kv_get("player_names") or {}
    tiers = [(report.confidence_tier(r["sharp_vig"], r["sharp_limit"], r["player_key"], cfg, r["confirm"]), r)
             for r in store.db.execute("""SELECT fl.*, fx.p1_name, fx.p2_name FROM flags fl JOIN fixtures fx
                                          USING(fixture_id) WHERE fl.live=1 AND fl.suspicious=0
                                          ORDER BY fl.last_edge DESC""")]
    for t, r in tiers:
        if t == "low":
            continue
        meta = markets.get(r["market_id"]) or {}
        lab = bet_label({"market_type": meta.get("type"), "period": meta.get("period"), "handicap": meta.get("handicap"),
                         "market_name": meta.get("name"), "player_key": r["player_key"],
                         "outcome_name": (meta.get("outcomes") or {}).get(r["outcome_id"], r["outcome_id"]),
                         "player_name": r["player_name"] if "player_name" in r.keys() and r["player_name"] else names.get(str(r["player_key"])),
                         "p1_name": r["p1_name"], "p2_name": r["p2_name"]})
        print(f"      {t.upper():5} {r['book']:<10} {em.fmt_american(r['last_price']):>5}  edge {r['last_edge']:+.1%}  "
              f"{lab}  ({r['p1_name']} v {r['p2_name']})")
    print(f"    props {sum(1 for r in rows if str(r['player_key']) != '0')}, game lines "
          f"{sum(1 for r in rows if str(r['player_key']) == '0')}")


def print_link_samples(store, n: int = 3) -> None:
    for (book,) in store.db.execute("SELECT DISTINCT book FROM flags WHERE live=1"):
        links = [r[0] for r in store.db.execute(
            "SELECT betslip FROM flags WHERE live=1 AND book=? ORDER BY last_edge DESC LIMIT ?", (book, n))]
        print(f"  link samples {book}: {links}")
    paths = {}
    for book, fxs in (getattr(store, "_last_quotes", None) or {}).items():
        for fx in list(fxs.values())[:50]:
            for m in fx.values():
                for o in m.values():
                    for q in o.values():
                        if q.link and len(paths.setdefault(book, [])) < n and q.link not in paths[book]:
                            paths[book].append(q.link)
    for book, ps in paths.items():
        print(f"  game-page samples {book}: {ps}")


def print_bonus_picks(store, cfg, n: int = 8) -> None:
    """The same ranking as the board's Promos tab in Bonus bet mode, for reading from a log."""
    from labels import bet_label
    pool = report.promo_pool(store, cfg)
    for book in dict.fromkeys(r["book"] for r in pool):
        rows = sorted((r for r in pool if r["book"] == book), key=lambda r: -r["conv"])[:n]
        print(f"  best bonus-bet uses at {book} (keeps = share of the bonus you'd expect to turn into cash):")
        for r in rows:
            am = em.decimal_to_american(r["price"])
            print(f"    keeps {r['conv']:.0%}  {am:+d}  {bet_label(r)}  ({r['p1_name']} v {r['p2_name']}, {r['start']})")


def cmd_report(args, cfg, store) -> None:
    path = report.build(store, cfg, cfg["board_path"])
    print(path)
    print_bonus_picks(store, cfg)
    print_confidence_check(store, cfg)
    print_link_samples(store)
    if args.open:
        webbrowser.open(pathlib.Path(path).resolve().as_uri())


def cmd_export(args, cfg, store) -> None:
    out = args.out or os.path.join(os.path.dirname(cfg["db_path"]), "flags.csv")
    rows = store.db.execute("""SELECT fl.*, fx.league, fx.p1_name, fx.p2_name, fx.start_time FROM flags fl
                               LEFT JOIN fixtures fx USING(fixture_id) ORDER BY first_ts""").fetchall()
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        if rows:
            w.writerow(rows[0].keys())
            for r in rows:
                w.writerow(list(r))
    print(f"{len(rows)} flags -> {out}")


def cmd_alerts(args, cfg, store) -> None:
    if args.action == "off":
        cfg["ntfy_topic"] = ""
        save_config(args.config, cfg)
        print("Phone alerts turned off.")
        return
    if args.action == "setup" or not cfg.get("ntfy_topic"):
        if not cfg.get("ntfy_topic") or args.action == "setup" and args.new:
            cfg["ntfy_topic"] = alerts.new_topic()
            save_config(args.config, cfg)
        print("Phone alerts use the free ntfy app.\n"
              "  1. Install 'ntfy' from the App Store or Google Play.\n"
              "  2. In the app, tap + (Subscribe to topic) and enter exactly:\n\n"
              f"        {cfg['ntfy_topic']}\n\n"
              "     Keep this name private: anyone with it can read your alerts.\n"
              "  3. Come back here; a test alert is being sent now.")
    err = alerts.send(cfg["ntfy_topic"], "EV scanner connected",
                      "Alerts are working. You'll get one when a scan finds a new high-confidence +EV bet.",
                      server=cfg.get("ntfy_server") or alerts.DEFAULT_SERVER, tags="white_check_mark")
    print("Test alert sent." if err is None else f"Test alert failed: {err}")


def cmd_bets(args, cfg, store) -> None:
    tracker.menu(store)
    report.build(store, cfg, cfg["board_path"])


def cmd_bet(args, cfg, store) -> None:
    price = tracker.parse_price(args.price) if args.price else None
    if args.price and price is None:
        raise SystemExit(f"Couldn't read price {args.price!r}; use +120, -110 or 2.2")
    try:
        bid = tracker.add_bet(store, args.id, args.stake, price, args.bonus)
    except ValueError as e:
        raise SystemExit(str(e))
    b = [x for x in tracker.all_bets(store) if x["bet_id"] == bid][0]
    print(f"Logged bet #{bid}: {b['label']} at {b['book']} {em.fmt_american(b['price'])}, ${b['stake']:.2f}"
          f"{' (bonus)' if b['is_bonus'] else ''}. Expected profit ${b['expected']:.2f}.")
    report.build(store, cfg, cfg["board_path"])


def cmd_settle(args, cfg, store) -> None:
    try:
        tracker.settle(store, args.bet_id, args.result)
    except ValueError as e:
        raise SystemExit(str(e))
    print(f"Bet #{args.bet_id} settled as {tracker.RESULTS[args.result.lower()]}.")
    report.build(store, cfg, cfg["board_path"])


def cmd_usage(args, cfg, store) -> None:
    budget = Budget(store, cfg)
    api = make_api(cfg, store, budget)
    u = find_subscription_usage(api.account())
    print(json.dumps(u, indent=2) if u else "Could not read usage from /v4/account.")
    print(f"Local ledger this month: {store.requests_this_month()} requests")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="+EV research scanner (never places bets)")
    p.add_argument("--config", default=os.path.join(HERE, "config.json"))
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover"); d.add_argument("--save", action="store_true"); d.add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("plan")
    s = sub.add_parser("scan")
    s.add_argument("--every", type=float, help="minutes between scans; omit for a single scan")
    s.add_argument("--open", action="store_true", help="open the board in your browser")
    s.add_argument("--no-grade", dest="grade", action="store_false", help="skip closing-line grading after the scan")
    s.add_argument("--max-requests", type=int, help="hard cap on billable requests for one scan")
    s.add_argument("--max-fixtures", type=int)
    g = sub.add_parser("grade"); g.add_argument("--max-fixtures", type=int)
    r = sub.add_parser("report"); r.add_argument("--open", action="store_true")
    e = sub.add_parser("export"); e.add_argument("--out")
    sub.add_parser("usage")
    a = sub.add_parser("alerts", help="set up free phone alerts (ntfy)")
    a.add_argument("action", nargs="?", default="test", choices=["setup", "test", "off"])
    a.add_argument("--new", action="store_true", help="with setup: make a new private topic")
    sub.add_parser("bets", help="bet tracker menu: log, settle, results")
    b = sub.add_parser("bet", help="log a bet by board ID")
    b.add_argument("id", type=int); b.add_argument("stake", type=float)
    b.add_argument("--price", help="price you got, e.g. +120; default is the board price")
    b.add_argument("--bonus", action="store_true", help="it was a bonus bet")
    st = sub.add_parser("settle", help="enter a result: win, loss, push or void")
    st.add_argument("bet_id", type=int); st.add_argument("result", choices=sorted(tracker.RESULTS))
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    if not os.path.exists(args.config):
        save_config(args.config, cfg)
        print(f"Created {args.config}; edit it to change books, leagues, bankroll or thresholds.")
    store = Store(cfg["db_path"])
    try:
        {"discover": cmd_discover, "plan": cmd_plan, "scan": cmd_scan_loop, "grade": cmd_grade,
         "report": cmd_report, "export": cmd_export, "usage": cmd_usage, "alerts": cmd_alerts,
         "bets": cmd_bets, "bet": cmd_bet, "settle": cmd_settle}[args.cmd](args, cfg, store)
    except QuotaExhausted as e:
        raise SystemExit(f"OddsPapi quota exhausted: {e}. It resets on the 1st of the month.")
    except BudgetExceeded as e:
        raise SystemExit(f"Stopped to protect your request budget: {e}")


if __name__ == "__main__":
    main()
