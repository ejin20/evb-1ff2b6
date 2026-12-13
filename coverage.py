"""One-time test: which extra sharp books are worth averaging with Pinnacle?

Usage: python coverage.py singbet sbobet circasports betcris
Costs one request per book. DraftKings' and Pinnacle's prices come from the last scan in the
database (no requests). For each candidate it reports, against DraftKings' bets in that scan:
  - coverage: the share of DraftKings' bets the book prices, game lines and props separately,
    and by league
  - margin: the book's average overround on two-way markets (lower is sharper)
  - agreement: how far the book's no-vig chance is from Pinnacle's on the same two-way markets
"""
import statistics
import sys
from collections import defaultdict

import engine
import ev_math as em
from evscan import load_config
from oddspapi import ApiError, OddsPapi
from store import Store


def main(candidates):
    cfg = load_config("config.json")
    store = Store(cfg["db_path"])
    row = store.db.execute("SELECT MAX(scan_id) FROM prices").fetchone()
    if not row or row[0] is None:
        sys.exit("No scan in the database yet: run a scan first.")
    scan_id = row[0]
    markets = engine.parse_markets(store.kv_get("markets") or [])
    league = {r[0]: r[1] for r in store.db.execute("SELECT fixture_id, league FROM fixtures")}

    def is_prop(mid, pk):
        return str(pk) != "0" or bool((markets.get(mid) or {}).get("player_prop"))

    # (fixture, market, outcome, player) -> price, per book, from the last scan
    books = defaultdict(dict)
    for fid, book, mid, oid, pk, price in store.db.execute(
            "SELECT fixture_id, book, market_id, outcome_id, player_key, price FROM prices "
            "WHERE scan_id=? AND active=1", (scan_id,)):
        books[book][(fid, mid, oid, str(pk))] = price
    target = (cfg.get("target_books") or ["draftkings"])[0]
    dk = books.get(target, {})
    pin = books.get("pinnacle", {})
    print(f"Last scan #{scan_id}: {target} has {len(dk)} priced outcomes "
          f"({sum(1 for k in dk if not is_prop(k[1], k[3]))} game-line, "
          f"{sum(1 for k in dk if is_prop(k[1], k[3]))} prop); "
          f"pinnacle covers {cover(dk, pin, is_prop)}.\n")

    api = OddsPapi(cfg["api_key"])
    tour_ids = [int(l["tournament_id"]) for l in cfg["leagues"]]
    results = []
    for book in candidates:
        quotes = {}
        try:
            for i in range(0, len(tour_ids), 3):
                payload = api.odds_by_tournaments(book, tour_ids[i:i + 3])
                _, q = engine.parse_odds_payload(payload, book)
                quotes.update(q)
        except ApiError as e:
            print(f"{book}: request failed: {e}\n")
            continue
        flat = {}
        for fid, mk in quotes.items():
            for mid, outs in mk.items():
                for oid, players in outs.items():
                    for pk, q in players.items():
                        if q.active and q.price and q.price > 1:
                            flat[(fid, int(mid), int(oid), str(pk))] = q.price
        print(f"== {book}: {len(flat)} priced outcomes in these leagues")
        print(f"   covers {cover(dk, flat, is_prop)} of {target}'s bets "
              f"(Pinnacle + {book} together: {cover(dk, {**pin, **flat}, is_prop)})")
        by_league = defaultdict(lambda: [0, 0])
        for k in dk:
            lg = league.get(k[0]) or "?"
            by_league[lg][0] += 1
            by_league[lg][1] += k in flat
        print("   by league: " + ", ".join(f"{lg} {h}/{n} ({h / n:.0%})" for lg, (n, h) in sorted(by_league.items())))
        vigs, diffs = two_way_stats(flat, pin)
        if vigs:
            print(f"   margin: {statistics.median(vigs):.1%} median on two-way markets "
                  f"(pinnacle {statistics.median(two_way_stats(pin, {})[0]):.1%})")
        if diffs:
            print(f"   agreement with pinnacle: median gap {statistics.median(diffs):.1%} in win chance, "
                  f"{sum(d > 0.03 for d in diffs) / len(diffs):.0%} of shared markets differ by more than 3 points "
                  f"({len(diffs)} shared markets)")
        print()
        results.append(book)
    print(f"Requests used: {len(results) * ((len(tour_ids) + 2) // 3)}")


def cover(dk, other, is_prop):
    lines = [k for k in dk if not is_prop(k[1], k[3])]
    props = [k for k in dk if is_prop(k[1], k[3])]
    pct = lambda ks: f"{sum(k in other for k in ks) / len(ks):.0%}" if ks else "n/a"
    return f"{pct(lines)} of game lines, {pct(props)} of props"


def two_way_stats(prices, pin):
    """Median-able lists: overround of each two-way market, and |p - pinnacle p| where both price it."""
    groups = defaultdict(dict)
    for (fid, mid, oid, pk), p in prices.items():
        groups[(fid, mid, pk)][oid] = p
    pgroups = defaultdict(dict)
    for (fid, mid, oid, pk), p in pin.items():
        pgroups[(fid, mid, pk)][oid] = p
    vigs, diffs = [], []
    for key, outs in groups.items():
        if len(outs) != 2:
            continue
        oids = sorted(outs)
        vigs.append(em.overround([outs[o] for o in oids]))
        po = pgroups.get(key)
        if po and sorted(po) == oids:
            a = em.devig_multiplicative([outs[o] for o in oids])[0]
            b = em.devig_multiplicative([po[o] for o in oids])[0]
            diffs.append(abs(a - b))
    return vigs, diffs


if __name__ == "__main__":
    main(sys.argv[1:] or ["singbet", "sbobet", "circasports", "betcris"])
