"""Builds one self-contained HTML page: the live board and the closing-line results."""
from __future__ import annotations

import html
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

import ev_math as em
import tracker


def confidence_tier(sharp_vig, sharp_limit, player_key, cfg, confirm=None) -> str:
    """How far to trust a flag's fair price:
    - "super": passes the strict Pinnacle checks (low margin, real limit) AND the second-opinion
      sharp book (Circa) independently confirms the edge
    - "high": passes the strict Pinnacle checks, or Pinnacle's margin is up to 8% (limit at least
      $150) and Circa confirms the edge
    - "low": everything else, including any bet Circa clearly disputes
    Player props get their own (looser) strict thresholds: sharp books price them with more margin."""
    if confirm == "disputed":   # a second sharp book says the edge isn't there
        return "low"
    prop = str(player_key or "0") != "0"
    rv = float(cfg.get("prop_reliable_sharp_vig" if prop else "reliable_sharp_vig", 0.065 if prop else 0.045))
    ll = float(cfg.get("prop_low_sharp_limit" if prop else "low_sharp_limit", 250 if prop else 500))
    vig = sharp_vig or 0
    strict = vig <= rv and not (sharp_limit is not None and sharp_limit < ll)
    if strict:
        return "super" if confirm == "confirmed" else "high"
    if (confirm == "confirmed" and vig <= float(cfg.get("confirmed_max_sharp_vig", 0.08))
            and not (sharp_limit is not None and sharp_limit < float(cfg.get("confirmed_min_sharp_limit", 150)))):
        return "high"
    return "low"


def low_confidence(sharp_vig, sharp_limit, player_key, cfg, confirm=None) -> bool:
    return confidence_tier(sharp_vig, sharp_limit, player_key, cfg, confirm) == "low"


def _group_stats(rows: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(str(r.get(key) or "?"), []).append(r)
    out = []
    for g, rs in groups.items():
        ci = em.mean_ci([r["clv"] for r in rs])
        out.append({"group": g, "n": ci["n"], "clv": ci["mean"], "lo": ci["lo"], "hi": ci["hi"],
                    "beat": sum(1 for r in rs if r["clv"] > 0) / len(rs),
                    "edge": sum(r["first_edge"] for r in rs) / len(rs)})
    out.sort(key=lambda d: -d["n"])
    return out


def book_softness(store, cfg, scan_id=None) -> List[Dict[str, Any]]:
    """How each target book's prices compare with the sharp fair price in one scan.
    Uses only high-confidence markets (sharp margin at or below reliable_sharp_vig)."""
    import engine
    if scan_id is None:
        row = store.db.execute("SELECT MAX(scan_id) FROM prices").fetchone()
        scan_id = row[0] if row else None
    if scan_id is None:
        return []
    rv = float(cfg.get("reliable_sharp_vig", 0.045))
    fees = cfg.get("fees", {}) or {}
    lo, hi = float(cfg.get("min_decimal_odds", 1.2)), float(cfg.get("max_decimal_odds", 6.0))
    per: Dict[str, List[float]] = {}
    for r in store.db.execute("""SELECT p.book, p.price, f.fair_p FROM prices p JOIN fair f
            ON f.scan_id=p.scan_id AND f.fixture_id=p.fixture_id AND f.market_id=p.market_id
            AND f.outcome_id=p.outcome_id AND f.player_key=p.player_key
            WHERE p.scan_id=? AND p.active=1 AND f.sharp_vig<=?""", (scan_id, rv)):
        if r["book"] not in cfg.get("target_books", []) or not (lo <= r["price"] <= hi):
            continue
        per.setdefault(r["book"], []).append(r["fair_p"] * engine.effective_price(r["book"], r["price"], fees) - 1)
    out = []
    for book, xs in per.items():
        xs.sort()
        n = len(xs)
        out.append({"book": book, "n": n, "median": xs[n // 2], "mean": sum(xs) / n,
                    "pos": sum(1 for x in xs if x > 0) / n,
                    "flag": sum(1 for x in xs if x >= float(cfg.get("min_edge", 0.02))) / n})
    out.sort(key=lambda d: -d["median"])
    return out


def _latest_rows(store, cfg):
    """Every active price in the latest scan joined with its fair probability and fixture,
    for games that haven't started. Yields dicts with market metadata attached."""
    import engine
    row = store.db.execute("SELECT MAX(scan_id) FROM prices").fetchone()
    scan_id = row[0] if row else None
    if scan_id is None:
        return
    markets = engine.parse_markets(store.kv_get("markets") or [])
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for r in store.db.execute("""SELECT p.book, p.price, p.fixture_id, p.market_id, p.outcome_id, p.player_key,
            p.main_line, f.fair_p, f.sharp_vig,
            (SELECT fl.player_name FROM flags fl WHERE fl.fixture_id=p.fixture_id AND fl.player_key=p.player_key
             AND p.player_key<>'0' LIMIT 1) AS player_name, fx.p1_name, fx.p2_name, fx.league,
            COALESCE(fx.true_start_time, fx.start_time) AS start
            FROM prices p JOIN fair f ON f.scan_id=p.scan_id AND f.fixture_id=p.fixture_id
            AND f.market_id=p.market_id AND f.outcome_id=p.outcome_id AND f.player_key=p.player_key
            JOIN fixtures fx ON fx.fixture_id=p.fixture_id
            WHERE p.scan_id=? AND p.active=1""", (scan_id,)):
        if str(r["start"] or "") <= now_iso:
            continue
        st = engine.parse_iso(r["start"])
        if st is not None and not engine.on_today(st, datetime.now(timezone.utc), cfg):
            continue
        meta = markets.get(r["market_id"]) or {}
        d = dict(r)
        d.update({"market_type": meta.get("type"), "period": meta.get("period"), "handicap": meta.get("handicap"),
                  "market_name": meta.get("name"), "outcome_name": (meta.get("outcomes") or {}).get(r["outcome_id"])})
        yield d


def promo_pool(store, cfg, per_book: int = 700) -> List[Dict[str, Any]]:
    """Candidate bets for promos (bonus bets, profit boosts, no-sweat bets), per sportsbook.
    Game lines only, high-confidence fair prices, no part-game winners (they can end tied),
    nothing that looks mispriced. The page scores them for each kind of promo."""
    import engine
    lo, hi = float(cfg.get("promo_min_decimal", 1.2)), float(cfg.get("promo_max_decimal", 11.0))
    fees = cfg.get("fees") or {}
    books = [b for b in cfg.get("target_books", []) if b not in fees]
    sus = float(cfg.get("suspicious_edge", 0.10))
    per: Dict[str, List[Dict[str, Any]]] = {b: [] for b in books}
    for d in _latest_rows(store, cfg) or []:
        if d["book"] not in per or str(d["player_key"]) != "0" or not (lo <= d["price"] <= hi):
            continue
        if low_confidence(d["sharp_vig"], None, "0", cfg):
            continue
        if d["market_type"] == "moneyline" and str(d["period"]) not in ("result", "fulltime"):
            continue
        d["conv"] = d["fair_p"] * (d["price"] - 1)
        d["edge"] = d["fair_p"] * d["price"] - 1
        if d["edge"] > sus:
            continue
        per[d["book"]].append(d)
    out: List[Dict[str, Any]] = []
    keep = ("book", "price", "fair_p", "conv", "edge", "fixture_id", "market_id", "outcome_id", "player_key",
            "p1_name", "p2_name", "league", "start", "market_type", "period", "handicap", "market_name", "outcome_name")
    for b, rows in per.items():
        by_conv = sorted(rows, key=lambda d: -d["conv"])[:per_book]
        by_edge = sorted(rows, key=lambda d: -d["edge"])[:per_book // 2]
        seen = set()
        for d in by_conv + by_edge:
            k = (d["fixture_id"], d["market_id"], d["outcome_id"])
            if k not in seen:
                seen.add(k)
                out.append({x: d[x] for x in keep})
    return out


def boost_pool(store, cfg, max_legs: int = 8000) -> Dict[str, Any]:
    """Every bet our sportsbooks offer that has a fair price, for checking odds boosts by hand:
    games [{n, s, l}] and legs [game index, label, fair chance, {book: price}, low confidence, prop]."""
    from labels import bet_label
    fees = cfg.get("fees") or {}
    books = [b for b in cfg.get("target_books", []) if b not in fees]
    names = store.kv_get("player_names") or {}
    games: List[Dict[str, Any]] = []
    gi: Dict[str, int] = {}
    legs: List[list] = []
    by_key: Dict[tuple, list] = {}
    for d in _latest_rows(store, cfg) or []:
        fp = d["fair_p"]
        if d["book"] not in books or not fp or not 0 < fp < 1:
            continue
        k = (d["fixture_id"], d["market_id"], d["outcome_id"], d["player_key"])
        if k in by_key:
            by_key[k][3].setdefault(d["book"], round(d["price"], 3))
            continue
        prop = str(d["player_key"]) != "0"
        if prop and not d.get("player_name"):
            d["player_name"] = names.get(str(d["player_key"]))
        if d["fixture_id"] not in gi:
            gi[d["fixture_id"]] = len(games)
            games.append({"n": f"{d['p1_name'] or '?'} vs {d['p2_name'] or '?'}", "s": d["start"], "l": d["league"]})
        leg = [gi[d["fixture_id"]], bet_label(d), round(fp, 4), {d["book"]: round(d["price"], 3)},
               int(low_confidence(d["sharp_vig"], None, d["player_key"], cfg)), int(prop)]
        by_key[k] = leg
        legs.append(leg)
    legs.sort(key=lambda x: (str(games[x[0]]["s"]), x[0], x[5], x[1]))
    default = "draftkings" if "draftkings" in books else (books[0] if books else None)
    return {"book": default, "books": books, "games": games, "legs": legs[:max_legs]}


def likely_pool(store, cfg, per_book: int = 60) -> List[Dict[str, Any]]:
    """Legs for high-win-rate parlays: full-game moneylines, spreads and totals (and props, marked)
    that are more likely than not, with reliable fair prices, per sportsbook. For a given payout,
    the legs with the smallest book cut (best edge) give the highest chance of hitting, so each
    book keeps its best-priced likely legs."""
    lo_p, hi_p = float(cfg.get("likely_min_prob", 0.55)), float(cfg.get("likely_max_prob", 0.93))
    fees = cfg.get("fees") or {}
    books = [b for b in cfg.get("target_books", []) if b not in fees]
    sus = float(cfg.get("suspicious_edge", 0.10))
    per: Dict[str, List[Dict[str, Any]]] = {b: [] for b in books}
    keep = ("book", "price", "fair_p", "edge", "fixture_id", "market_id", "outcome_id", "player_key", "player_name",
            "p1_name", "p2_name", "league", "start", "market_type", "period", "handicap", "market_name", "outcome_name")
    for d in _latest_rows(store, cfg) or []:
        if d["book"] not in per or str(d["period"]) not in ("result", "fulltime"):
            continue
        prop = str(d["player_key"]) != "0"
        if not prop and d["market_type"] not in ("moneyline", "spreads", "totals"):
            continue
        if not (lo_p <= d["fair_p"] <= hi_p) or low_confidence(d["sharp_vig"], None, d["player_key"], cfg):
            continue
        d["edge"] = d["fair_p"] * d["price"] - 1
        if d["edge"] > sus or d["price"] <= 1.01:
            continue
        d.setdefault("player_name", None)
        per[d["book"]].append(d)
    out: List[Dict[str, Any]] = []
    for b, rows in per.items():
        best: Dict[tuple, Dict[str, Any]] = {}
        for d in rows:                                   # one line per side: the best-priced one
            k = side_key(d)
            if k not in best or d["edge"] > best[k]["edge"]:
                best[k] = d
        for d in sorted(best.values(), key=lambda d: -d["edge"])[:per_book]:
            out.append({x: d.get(x) for x in keep})
    return out


def odds_screen(store, cfg, max_games: int = 150) -> Dict[str, Any]:
    """Line shopping: for each upcoming game, the moneyline, main spread and main total,
    with every book's price, the fair price and each price's edge."""
    import engine
    fees = cfg.get("fees") or {}
    sharp = (cfg.get("sharp_books") or ["pinnacle"])[0]
    books = list(dict.fromkeys(list(cfg.get("target_books", [])) + list(cfg.get("sharp_books", []))))
    games: Dict[str, Dict[str, Any]] = {}
    for d in _latest_rows(store, cfg) or []:
        if str(d["player_key"]) != "0" or d["market_type"] not in ("moneyline", "spreads", "totals"):
            continue
        if str(d["period"]) not in ("result", "fulltime"):
            continue
        g = games.setdefault(d["fixture_id"], {"fixture_id": d["fixture_id"], "p1_name": d["p1_name"],
                                               "p2_name": d["p2_name"], "league": d["league"], "start": d["start"],
                                               "mk": {}})
        m = g["mk"].setdefault(d["market_id"], {"type": d["market_type"], "handicap": d["handicap"],
                                                "main": 0, "outs": {}})
        if d["book"] == sharp and d["main_line"]:
            m["main"] += 1
        o = m["outs"].setdefault(d["outcome_id"], {"name": d["outcome_name"], "fair_p": d["fair_p"], "px": {}})
        eff = engine.effective_price(d["book"], d["price"], fees)
        o["px"][d["book"]] = [round(d["price"], 4), round(d["fair_p"] * eff - 1, 4)]
    out = []
    for g in sorted(games.values(), key=lambda g: str(g["start"]))[:max_games]:
        chosen = []
        for typ in ("moneyline", "spreads", "totals"):
            cands = [m for m in g["mk"].values() if m["type"] == typ and len(m["outs"]) == 2]
            if not cands:
                continue
            # the sharp book's main line; otherwise the line closest to a coin flip
            m = max(cands, key=lambda m: (m["main"], -min(abs(o["fair_p"] - 0.5) for o in m["outs"].values()),
                                          sum(len(o["px"]) for o in m["outs"].values())))
            outs = sorted(m["outs"].values(), key=lambda o: str(o["name"]))
            chosen.append({"type": typ, "handicap": m["handicap"], "outs": outs})
        if chosen:
            out.append(dict({k: g[k] for k in ("fixture_id", "p1_name", "p2_name", "league", "start")}, markets=chosen))
    return {"books": books, "sharp": sharp, "games": out}


def side_key(r: Dict[str, Any]) -> tuple:
    """Bets that win and lose together: same game, bet type, part of game and side,
    whatever the line or book."""
    return (r["fixture_id"], r.get("market_type"), r.get("period"), r.get("player_key"), r.get("outcome_name"))


def dedupe_positions(rows: List[Dict[str, Any]], edge_key: str) -> List[Dict[str, Any]]:
    best: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        k = side_key(r)
        if k not in best or r[edge_key] > best[k][edge_key]:
            best[k] = r
    return list(best.values())


def collect(store, cfg) -> Dict[str, Any]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    board = []
    for r in store.db.execute("""SELECT fl.*, fx.league, fx.p1_name, fx.p2_name, fx.p1_id, fx.p2_id,
                                 COALESCE(fx.true_start_time, fx.start_time) AS start
                                 FROM flags fl JOIN fixtures fx USING(fixture_id)
                                 WHERE fl.live=1 AND COALESCE(fx.true_start_time, fx.start_time) > ?
                                 ORDER BY fl.last_edge DESC""", (now_iso,)).fetchall():
        d = dict(r)
        first = store.first_fair(d["fixture_id"], d["market_id"], d["outcome_id"], d["player_key"])
        d["market_first_fair"] = first["fair_p"] if first else None
        d["market_first_ts"] = first["ts"] if first else None
        d["tier"] = confidence_tier(d["sharp_vig"], d["sharp_limit"], d["player_key"], cfg, d.get("confirm"))
        board.append(d)

    graded = [dict(r) for r in store.db.execute("""SELECT fl.*, fx.league, fx.p1_name, fx.p2_name,
                    COALESCE(fx.true_start_time, fx.start_time) AS start FROM flags fl JOIN fixtures fx USING(fixture_id)
                    WHERE fl.clv IS NOT NULL ORDER BY start DESC""").fetchall()]
    # judge by the edge when first flagged (the price you could have taken), not the latest scan
    sus_edge = float(cfg.get("suspicious_edge", 0.10))
    for g in graded:
        g["suspicious"] = int(g["first_edge"] > sus_edge)
    for g in graded:
        g["confidence"] = confidence_tier(g["sharp_vig"], g["sharp_limit"], g["player_key"], cfg, g.get("confirm"))
        g["kind"] = "player prop" if str(g["player_key"]) != "0" else "game line"
    clean = dedupe_positions([g for g in graded if not g["suspicious"]], "first_edge")
    ci = em.mean_ci([g["clv"] for g in clean])
    no_close = store.db.execute("SELECT COUNT(*) FROM flags WHERE graded_ts IS NOT NULL AND clv IS NULL").fetchone()[0]
    pending = store.db.execute("SELECT COUNT(*) FROM flags WHERE graded_ts IS NULL").fetchone()[0]
    last_scan = store.db.execute("SELECT * FROM scans WHERE requests IS NOT NULL ORDER BY scan_id DESC LIMIT 1").fetchone()
    return {
        "generated": time.time(),
        "board": board,
        "graded": graded[:300],
        "summary": {"n": ci["n"], "clv": ci["mean"], "lo": ci["lo"], "hi": ci["hi"],
                    "beat": (sum(1 for g in clean if g["clv"] > 0) / len(clean)) if clean else None,
                    "edge": (sum(g["first_edge"] for g in clean) / len(clean)) if clean else None,
                    "suspicious_n": len(graded) - len(clean), "no_close": no_close, "pending": pending},
        "by_league": _group_stats(clean, "league"),
        "by_book": _group_stats(clean, "book"),
        "by_type": _group_stats(clean, "market_type"),
        "by_conf": _group_stats(clean, "confidence"),
        "by_kind": _group_stats(clean, "kind"),
        "softness": book_softness(store, cfg),
        "promos": promo_pool(store, cfg),
        "bonus_amount": float(cfg.get("bonus_amount", 25)),
        "odds": odds_screen(store, cfg),
        "fee_books": sorted((cfg.get("fees") or {}).keys()),
        "likely": likely_pool(store, cfg),
        "boosts": boost_pool(store, cfg),
        "mybets": tracker.summary(store),
        "last_scan": dict(last_scan) if last_scan else None,
        "feeds": store.kv_get("feed_age"),
        "arbs": [a for a in (store.kv_get("arbs") or []) if str(a.get("start") or "") > now_iso],
        "arb_total": float(cfg.get("arb_total_stake", 100)),
        "requests_month": store.requests_this_month(),
        "budget": int(cfg["monthly_request_budget"]),
        "settings": {k: cfg[k] for k in ("min_edge", "devig_method", "bankroll", "kelly_multiplier", "max_stake_pct",
                                          "sharp_books", "target_books", "reliable_sharp_vig", "low_sharp_limit",
                                          "prop_reliable_sharp_vig", "prop_low_sharp_limit")},
        "stake_round": float(cfg.get("stake_round", 1.0)),
        "scan_url": cfg.get("scan_url") or "",
    }


def build(store, cfg, path: str) -> str:
    data = collect(store, cfg)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    page = TEMPLATE.replace("/*DATA*/null", json.dumps(data, default=str).replace("</", "<\\/"))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, path)
    return path


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EV Board</title>
<style>
:root{--bg:#f6f5f2;--panel:#fff;--ink:#1d1f23;--muted:#6b6f78;--line:#e4e2dc;--pos:#0f7b4f;--pos-bg:#e3f4ec;
--neg:#b3261e;--neg-bg:#fbe9e7;--warn:#8a5a00;--warn-bg:#fdf3dc;--accent:#2b59c3;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#141518;--panel:#1c1e22;--ink:#e8e8ea;--muted:#9a9ea8;--line:#2c2f35;
--pos:#5fd39d;--pos-bg:#17352a;--neg:#ff8a80;--neg-bg:#3a1d1b;--warn:#f5c06a;--warn-bg:#3a2e14;--accent:#8fb0ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-size:14px;line-height:1.4}
header{padding:16px 16px 0;max-width:1180px;margin:0 auto}
h1{font-size:20px;margin:0 0 2px;letter-spacing:-.01em}.sub{color:var(--muted);font-size:12.5px}
[hidden]{display:none!important}
.scanbtn{display:inline-block;padding:7px 14px;border-radius:8px;background:#1a7f37;color:#fff!important;font-weight:600;text-decoration:none}
nav{display:flex;gap:4px;margin-top:14px;border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none}
nav button{white-space:nowrap;flex:0 0 auto;background:none;border:0;padding:8px 12px;font:inherit;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent}
nav button.on{color:var(--ink);border-bottom-color:var(--ink);font-weight:600}
main{max-width:1180px;margin:0 auto;padding:12px 16px 40px}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:4px 0 12px}
select,input{font:inherit;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--ink)}
label{color:var(--muted);font-size:12.5px;display:flex;gap:6px;align-items:center}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}
th{text-align:left;font-weight:600;font-size:11.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.edge{font-weight:700;color:var(--pos)}.pill{display:inline-block;padding:1px 7px;border-radius:99px;font-size:12px;font-weight:600}
.pos{background:var(--pos-bg);color:var(--pos)}.neg{background:var(--neg-bg);color:var(--neg)}.warnp{background:var(--warn-bg);color:var(--warn)}
.muted{color:var(--muted)}.small{font-size:12px}a{color:var(--accent)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px}
.card .k{font-size:11.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}.card .v{font-size:22px;font-weight:700;margin-top:2px}
h2{font-size:15px;margin:20px 0 8px}.note{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--warn);padding:10px 12px;border-radius:6px;margin:10px 0;color:var(--muted)}
.empty{padding:30px;text-align:center;color:var(--muted);background:var(--panel);border:1px dashed var(--line);border-radius:8px}
details summary{cursor:pointer;color:var(--accent)}details div{padding:2px 0}table.odds td,table.odds th{padding:6px 8px}table.odds td:first-child,table.odds th:first-child{position:sticky;left:0;background:var(--panel);z-index:1}table.odds tr.mstart td{border-top:2px solid var(--line)}.bestp{background:var(--pos-bg);color:var(--pos);font-weight:700}.cardsm{display:none}.fc{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:8px}
.fh{display:flex;justify-content:space-between;align-items:baseline}.fh .edge{font-size:17px}
.kv{display:grid;grid-template-columns:repeat(4,1fr);gap:4px;margin-top:6px}.kv span{display:block;font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
@media (max-width:760px){ table.wide{display:none}.cardsm{display:block}
 table.resp thead{display:none}table.resp,table.resp tbody,table.resp tr,table.resp td{display:block;width:100%}
 table.resp tr{border-bottom:1px solid var(--line);padding:8px 4px}table.resp td{border:0;padding:3px 8px;text-align:left}
 table.resp td[data-l]::before{content:attr(data-l)": ";color:var(--muted);font-size:12px}
}
</style></head><body>
<header><h1>EV Board</h1><div class="sub" id="sub"></div>
<nav><button class="on" data-t="board">Board</button><button data-t="odds">Odds</button><button data-t="parlays">Parlays</button><button data-t="promos">Promos</button><button data-t="boosts">Boosts</button><button data-t="plan">Bonus plan</button><button data-t="arbs">Arbs</button><button data-t="results">Results</button><button data-t="about">How to read</button></nav></header>
<main>
<section id="board"></section><section id="odds" hidden></section><section id="parlays" hidden></section><section id="promos" hidden></section><section id="boosts" hidden></section><section id="plan" hidden></section><section id="arbs" hidden></section><section id="results" hidden></section><section id="about" hidden></section>
</main>
<script>
const D=/*DATA*/null;
const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const pct=(x,d=1)=>x==null||isNaN(x)?"–":(x*100).toFixed(d)+"%";
const spct=(x,d=1)=>x==null||isNaN(x)?"–":(x>0?"+":"")+(x*100).toFixed(d)+"%";
function ageTxt(m){return m<1?"under 1 min":m<90?`${Math.round(m)} min`:`${(m/60).toFixed(1)} h`}
function okTxt(r){return r.worst_price&&r.worst_price<r.last_price?`<div class="small muted" title="Still +EV (at least 1% edge) at this price or better. If the app shows a worse price than this, skip it.">ok to ${am(r.worst_price)}</div>`:""}
function am(dec){if(!dec||dec<=1)return"–";const a=dec>=2?Math.round((dec-1)*100):Math.round(-100/(dec-1));return a>0?"+"+a:String(a)}
const t=iso=>{const d=new Date(iso);return isNaN(d)?esc(iso):d.toLocaleString([], {weekday:"short",hour:"numeric",minute:"2-digit"})};
const ago=ts=>{const m=Math.round((Date.now()/1000-ts)/60);return m<60?m+"m ago":m<1440?Math.round(m/60)+"h ago":Math.round(m/1440)+"d ago"};
const team=(r,o)=>{const n=String(o);if(n==="1")return r.p1_name||"Team 1";if(n==="2")return r.p2_name||"Team 2";if(n.toUpperCase()==="X")return"Draw";return n};
const game=r=>`${esc(r.p1_name||r.p1_id||"?")} vs ${esc(r.p2_name||r.p2_id||"?")}`;
function lineOf(r){const h=Number(r.handicap);return isNaN(h)?"":String(h)}
function betLabel(r){const mt=String(r.market_type||""),o=String(r.outcome_name||""),h=lineOf(r);
 if(String(r.player_key??"0")!=="0")return [`${o} ${h} ${statName(mt)}`,"player prop"];
 if(mt.startsWith("teamtotals")){const tm=mt.endsWith("team1")?(r.p1_name||"Team 1"):(r.p2_name||"Team 2");return [`${tm} ${o} ${h}`,"team total"]}
 if(mt==="totals")return [`${o} ${h}`,"game total"];
 if(mt==="spreads"){const h1=Number(r.handicap),tm=team(r,o);const v=o==="2"?-h1:h1;return [`${tm} ${v>0?"+":""}${v}`,"spread · confirm the sign on the book"]}
 if(mt==="moneyline")return [team(r,o),"moneyline"];
 return [team(r,o)+(h&&h!=="0"?" "+h:""),r.market_name]}
const partial=r=>r.period&&!["result","fulltime"].includes(String(r.period));
function bet(r){let [s,sub]=betLabel(r);if(r.player_name)s=r.player_name+" "+s;
 return `<b>${esc(s)}</b>${partial(r)?' <span class="pill warnp">part of game</span>':""}${isProp(r)?' <span class="pill warnp" title="Player props are new in the scanner: check the Results tab before trusting them">prop · new</span>':""}<div class="small muted">${esc(sub)} · ${esc(r.market_name)}</div>`}
const isProp=r=>String(r.player_key??"0")!=="0";
const lowConf=r=>{if(r.tier)return r.tier==="low";const S=D.settings,pr=isProp(r);return r.sharp_vig>(pr?S.prop_reliable_sharp_vig:S.reliable_sharp_vig)||(r.sharp_limit!=null&&r.sharp_limit<(pr?S.prop_low_sharp_limit:S.low_sharp_limit))};
const STATS={points:"points",rebounds:"rebounds",assists:"assists",threes:"threes",ptsass:"pts + ast",ptsreb:"pts + reb",rebass:"reb + ast",ptsrebass:"pts + reb + ast",passyards:"passing yards",rushyards:"rushing yards",receivingyards:"receiving yards",rushrec:"rush + rec yards",receptions:"receptions",passattempts:"pass attempts",passcompletions:"completions",rushattempts:"rush attempts",passtds:"passing TDs",interceptions:"interceptions",tacass:"tackles + assists",kickingpoints:"kicking points",longestpasscomp:"longest completion",longestrushyards:"longest rush",longestreception:"longest reception",kills:"kills",headshots:"headshots"};
const statName=mt=>{const k=String(mt||"").split("-").slice(1).join("-");return STATS[k]||k};
function feedTxt(){const F=D.feeds;if(!F||!F.books)return"";const bad=Object.entries(F.books).filter(([b,m])=>m!=null&&m>F.behind_minutes);
 if(!bad.length)return"";return `<div style="margin-top:6px"><span class="pill neg">feed behind</span> <span class="small">At the last scan, ${bad.map(([b,m])=>`${esc(b)}'s newest price was ${Math.round(m)} min old`).join(", ")}. Its prices on this board may already have changed: check the app before betting.</span></div>`}
function sub(){const ls=D.last_scan;$("#sub").innerHTML=`Updated ${new Date(D.generated*1000).toLocaleString()}`+
 (ls?` · last scan ${ago(ls.ts)}: ${ls.fixtures} games, ${ls.flags} flags`:"")+
 ` · ${D.requests_month}/${D.budget} API requests this month`+feedTxt()+
 (D.scan_url?`<div style="margin-top:8px"><a class="scanbtn" href="${esc(D.scan_url)}" target="_blank" rel="noopener">↻ Run a new scan</a> <span class="small muted">Opens GitHub: tap <b>Run workflow</b>, then the green <b>Run workflow</b> button. Reload this page in about 2 minutes. Uses 4 requests.</span></div>`:"")}
function board(){
 const rows=D.board;const books=[...new Set(rows.map(r=>r.book))].sort(),lgs=[...new Set(rows.map(r=>r.league))].sort();
 let h=`<div class="filters"><label>Book <select id="fb"><option value="">All</option>${books.map(b=>`<option>${esc(b)}</option>`).join("")}</select></label>
 <label>League <select id="fl"><option value="">All</option>${lgs.map(b=>`<option>${esc(b)}</option>`).join("")}</select></label>
 <label>Min edge <input id="fe" type="number" step="0.5" value="${(D.settings.min_edge*100).toFixed(1)}" style="width:70px">%</label>
 <label>Type <select id="fk"><option value="">All bets</option><option value="g">Game lines</option><option value="p">Player props</option></select></label><label>Sort <select id="fo"><option value="edge">Best edge</option><option value="time">Start time</option></select></label><label><input id="fc" type="checkbox"> show low-confidence</label><label><input id="fs" type="checkbox"> show suspicious</label></div><div id="tb"></div>`;
 $("#board").innerHTML=h;["#fb","#fl","#fe","#fs","#fc","#fo","#fk"].forEach(s=>$(s).addEventListener("input",draw));
 try{const sv=JSON.parse(localStorage.getItem("evf")||"{}");if(sv.b)$("#fb").value=sv.b;if(sv.l)$("#fl").value=sv.l;if(sv.so)$("#fo").value=sv.so}catch(e){}
 draw()}
const sideKey=r=>[r.fixture_id,r.market_type,r.period,r.player_key,r.outcome_name].join("|");
function groupRows(rows){const g=new Map();
 for(const r of rows){const k=sideKey(r);if(!g.has(k))g.set(k,[]);g.get(k).push(r)}
 return [...g.values()].map(rs=>{rs.sort((a,b)=>b.last_edge-a.last_edge);const p=rs[0];
  const books=rs.filter(r=>r!==p&&r.market_id===p.market_id&&r.outcome_id===p.outcome_id);
  const lines=rs.filter(r=>r!==p&&!(r.market_id===p.market_id&&r.outcome_id===p.outcome_id));
  return {p,books,lines,n:rs.length}})}
function fixLink(u){if(/pointsbet\.com/.test(u))return "https://sportsbook.fanatics.com/";
 const fd=/sportsbook\.fanduel\.com\/addToBetslip\?/.test(u)&&u.match(/[?&]marketId=([^&]+)/),fs=u.match(/[?&]selectionId=([^&]+)/);
 if(fd&&fs)return `https://sportsbook.fanduel.com/addToBetslip?marketId%5B0%5D=${fd[1]}&selectionId%5B0%5D=${fs[1]}`;return /draftkings\.com\/event\/.*outcomes=0ML/.test(u)?u.split("?")[0]:u.replace(/#/g,"%23")}
function bookLink(r){return r.betslip&&/^https?:/.test(r.betslip)?`<a href="${esc(fixLink(r.betslip))}" target="_blank" rel="noopener">${esc(r.book)}</a>`:esc(r.book)}
function lineTxt(r){return betLabel(r)[0]}
function draw(){
 const b=$("#fb").value,l=$("#fl").value,me=parseFloat($("#fe").value)/100||0,ss=$("#fs").checked,sc=$("#fc").checked,so=$("#fo").value,fk=$("#fk").value;
 try{localStorage.setItem("evf",JSON.stringify({b,l,so}))}catch(e){}
 const kindOk=r=>!fk||(fk==="p")===isProp(r);
 const rows=D.board.filter(r=>(!b||r.book===b)&&(!l||r.league===l)&&kindOk(r)&&r.last_edge>=me&&(ss||!r.suspicious)&&(sc||!lowConf(r)));
 const hiddenG=groupRows(D.board.filter(r=>!sc&&kindOk(r)&&lowConf(r)&&(ss||!r.suspicious))).length;
 const G=groupRows(rows);
 const lag=x=>(x.p.tier==="super"?4:0)+(x.p.lag_note&&x.p.live?2:0)+(x.p.confirm==="confirmed"&&x.p.live?1:0);
 G.sort(so==="time"?(x,y)=>String(x.p.start).localeCompare(String(y.p.start))||y.p.last_edge-x.p.last_edge:(x,y)=>lag(y)-lag(x)||y.p.last_edge-x.p.last_edge);
 if(!G.length){$("#tb").innerHTML=`<div class="empty">No flags right now${D.board.length?" with these filters":""}${hiddenG?` (${hiddenG} low-confidence bet${hiddenG>1?"s":""} hidden)`:""}. Most scans find few or none; that's normal when books agree with the sharp price.</div>`;return}
 const cards=[];
 const body=G.map(({p:r,books,lines,n})=>{
  const mv=[];if(r.market_first_fair!=null&&Math.abs(r.last_fair_p-r.market_first_fair)>=.003)
   mv.push(`fair ${pct(r.market_first_fair)} → ${pct(r.last_fair_p)} ${r.last_fair_p>r.market_first_fair?"(toward this bet)":"(away from this bet)"}`);
  if(Math.abs(r.last_price-r.first_price)>1e-9)mv.push(`${esc(r.book)} ${am(r.first_price)} → ${am(r.last_price)}`);
  const notes=[];if(r.lag_note)notes.push(`<span class="pill pos" title="${esc(r.lag_note)}">⚡ ${esc(r.book)} behind</span> <span class="small">${esc(r.lag_note)}. Bet soon: these close fast.</span><br>`);
  if(r.confirm==="confirmed")notes.push(`<span class="pill pos" title="${esc(r.confirm_note||"")}">✓ confirmed by 2 sharp books</span> <span class="small muted">${esc(r.confirm_note||"")}</span><br>`);
  if(r.confirm==="neutral")notes.push(`<span class="small muted">${esc(r.confirm_note||"")}</span><br>`);
  if(r.confirm==="disputed")notes.push(`<span class="pill neg" title="${esc(r.confirm_note||"")}">second sharp book disagrees</span> <span class="small muted">${esc(r.confirm_note||"")}</span><br>`);
  if(r.gone_note)notes.push(`<span class="pill neg" title="${esc(r.gone_note)}">probably gone</span> <span class="small">${esc(r.gone_note)}.</span><br>`);
  if(r.suspicious)notes.push(`<span class="pill warnp">check line</span>`);
  if(r.tier==="super")notes.push(`<span class="pill" style="background:#1a7f37;color:#fff;font-weight:700" title="Passes the strictest checks: Pinnacle's price is tight with a real limit, and Circa independently confirms the edge">★ SUPER HIGH CONFIDENCE</span><br>`);
  if(lowConf(r))notes.push(`<span class="pill warnp" title="The sharp book's margin is high or its betting limit is low, so its fair price is a weaker benchmark">low confidence</span>`);
  notes.push(`<span class="small muted">${r.price_age_min!=null?`${esc(r.book)} price ${ageTxt(r.price_age_min)} old at the scan · `:""}first seen ${ago(r.first_ts)}, in ${r.seen_count} scan${r.seen_count>1?"s":""} · sharp vig ${pct(r.sharp_vig)}</span>`);
  const also=books.length?`<div class="small muted" style="margin-top:3px">Also at ${books.map(x=>`${bookLink(x)} ${am(x.last_price)} (${spct(x.last_edge)}, ID ${x.flag_id})`).join(", ")}</div>`:"";
  const alt=lines.length?`<details class="small" style="margin-top:4px"><summary>${lines.length} other line${lines.length>1?"s":""} on this side</summary>${
    lines.map(x=>`<div>${esc(lineTxt(x))} · ${bookLink(x)} ${am(x.last_price)} · <span class="edge">${spct(x.last_edge)}</span> · ID ${x.flag_id}</div>`).join("")}
    <div class="muted">These win and lose together with the main pick, so treat them as one bet: pick one line, not all of them.</div></details>`:"";
  const mvs=mv.join("<br>")||'<span class="muted">no movement yet</span>';
  cards.push(`<div class="fc"><div class="fh"><span class="small muted">${t(r.start)} · ${esc(r.league||"")}</span><span class="edge">${spct(r.last_edge)}</span></div>
  <div class="small">${game(r)}</div><div style="margin:4px 0">${bet(r)}<div class="small muted">Board ID ${r.flag_id}</div>${also}${alt}</div>
  <div class="kv"><div><span>Book</span>${bookLink(r)}</div><div><span>Price</span><b>${am(r.last_price)}</b>${okTxt(r)}</div><div><span>Fair</span>${am(1/r.last_fair_p)}</div><div><span>Stake</span>${stakeTxt(r.stake)}</div></div>
  <div class="small" style="margin-top:6px">${mvs}</div><div style="margin-top:4px">${notes.join(" ")}</div></div>`);
  return `<tr><td>${t(r.start)}<div class="small muted">${esc(r.league||"")}</div></td><td>${game(r)}</td>
  <td>${bet(r)}<div class="small muted">Board ID ${r.flag_id}</div>${also}${alt}</td><td>${bookLink(r)}</td><td class="num"><b>${am(r.last_price)}</b>${okTxt(r)}</td>
  <td class="num">${am(1/r.last_fair_p)}<div class="small muted">${pct(r.last_fair_p)}</div></td>
  <td class="num edge">${spct(r.last_edge)}</td><td class="num">${stakeTxt(r.stake)}</td>
  <td class="small">${mvs}</td><td>${notes.join(" ")}</td></tr>`}).join("");
 const merged=rows.length-G.length;
 $("#tb").innerHTML=`<p class="small muted" style="margin:0 0 8px">${G.length} bet${G.length>1?"s":""}${merged?` (${rows.length} flags; ${merged} duplicate book${merged>1?"s or lines were":" or line was"} folded into the best one)`:""}</p>
 <table class="wide"><thead><tr><th>Start</th><th>Game</th><th>Bet</th><th>Best book</th><th class="num">Price</th>
 <th class="num">Fair</th><th class="num">Edge</th><th class="num">Stake</th><th>Movement</th><th>Notes</th></tr></thead><tbody>${body}</tbody></table><div class="cardsm">${cards.join("")}</div>
  <p class="small muted">Each row is one bet: the best price is shown, with other books and lines underneath. Stake is for that one bet only. ${D.settings.kelly_multiplier}× Kelly on a $${D.settings.bankroll} bankroll, capped at ${pct(D.settings.max_stake_pct,0)}. Prices move: confirm the line and price on the book before betting.${hiddenG?` ${hiddenG} low-confidence bet${hiddenG>1?"s":""} hidden: tick "show low-confidence" to see them.`:""}</p>`}
const BK={draftkings:"DK",fanduel:"FD",betmgm:"MGM",caesars:"CZR",fanatics:"FAN",kalshi:"Kalshi",pinnacle:"PIN",circasports:"Circa"};
function mktRows(g,m){return m.outs.map(o=>{const n=String(o.name);let lab;
  if(m.type==="moneyline")lab=team(g,n);
  else if(m.type==="spreads"){const h=Number(m.handicap),v=n==="2"?-h:h;lab=`${team(g,n)} ${v>0?"+":""}${v}`}
  else lab=`${n} ${m.handicap}`;return {lab,o}})}
function oddsTab(){const O=D.odds||{games:[]};if(!O.games.length){$("#odds").innerHTML=`<div class="empty">No upcoming games in the last scan.</div>`;return}
 const lgs=[...new Set(O.games.map(g=>g.league).filter(Boolean))].sort();
 $("#odds").innerHTML=`<p class="small muted" style="max-width:760px">Every book's price on the main lines, side by side. The best price on each side (after any fees, such as Kalshi's) is highlighted, with its edge against the fair price (${esc(BK[O.sharp]||O.sharp)} with its margin removed). Even when nothing is +EV, taking the best price is the easiest saving in betting.</p>
 <div class="filters"><label>Search <input id="os" type="search" placeholder="Team" style="width:160px"></label>
 <label>League <select id="ol"><option value="">All</option>${lgs.map(l=>`<option>${esc(l)}</option>`).join("")}</select></label>
 <label>Show <select id="om"><option value="">All markets</option><option value="moneyline">Moneyline</option><option value="spreads">Spread</option><option value="totals">Total</option></select></label></div><div id="ot"></div>`;
 const dr=()=>{const q=$("#os").value.trim().toLowerCase(),l=$("#ol").value,mf=$("#om").value;
  const G=O.games.filter(g=>(!l||g.league===l)&&(!q||`${g.p1_name} ${g.p2_name}`.toLowerCase().includes(q)));
  const shown=G.slice(0,40);const books=O.books;
  $("#ot").innerHTML=(shown.length?shown.map(g=>{const rows=g.markets.filter(m=>!mf||m.type===mf).flatMap(m=>mktRows(g,m).map((x,i)=>({...x,first:i===0,m})));
   if(!rows.length)return"";
   return `<div class="card" style="margin-bottom:12px;padding:10px 12px"><div class="fh"><b>${game(g)}</b><span class="small muted">${t(g.start)} · ${esc(g.league||"")}</span></div>
   <div style="overflow-x:auto;margin-top:6px"><table class="odds"><thead><tr><th>Bet</th>${books.map(b=>`<th class="num">${esc(BK[b]||b)}</th>`).join("")}<th class="num">Fair</th></tr></thead><tbody>${
   rows.map(({lab,o,first})=>{const tb=books.filter(b=>b!==O.sharp&&o.px[b]);const best=tb.length?Math.max(...tb.map(b=>o.px[b][1])):null;
    return `<tr${first?' class="mstart"':""}><td style="white-space:nowrap">${esc(lab)}</td>${books.map(b=>{const c=o.px[b];if(!c)return`<td class="num muted">–</td>`;
     const isBest=b!==O.sharp&&c[1]===best;return `<td class="num${isBest?" bestp":""}">${am(c[0])}${isBest&&c[1]>0?`<div class="small edge">${spct(c[1])}</div>`:""}</td>`}).join("")}
    <td class="num muted">${am(1/o.fair_p)}</td></tr>`}).join("")}</tbody></table></div></div>`}).join(""):`<div class="empty">No games match.</div>`)+
   (G.length>40?`<p class="small muted">Showing 40 of ${G.length} games: search or pick a league to narrow it down.</p>`:"")};
 ["#os","#ol","#om"].forEach(x=>$(x).addEventListener("input",dr));dr()}
function promosTab(){const P=D.promos||[];
 if(!P.length){$("#promos").innerHTML=`<div class="empty">No games to rank yet. Run a scan; this tab uses its prices.</div>`;return}
 const books=[...new Set(P.map(r=>r.book))];const def=books.includes("draftkings")?"draftkings":books[0];
 $("#promos").innerHTML=`<div class="filters"><label>Promo <select id="pm"><option value="bonus">Bonus bet</option><option value="boost">Profit boost</option><option value="nosweat">No-sweat / second-chance bet</option></select></label>
 <label>Book <select id="pb">${books.map(b=>`<option${b===def?" selected":""}>${esc(b)}</option>`).join("")}</select></label>
 <label><span id="pal">Amount</span> $<input id="pa" type="number" min="1" step="1" value="${D.bonus_amount}" style="width:80px"></label>
 <label id="pbw" hidden>Boost <input id="pbo" type="number" min="1" step="5" value="50" style="width:70px">%</label>
 <label id="pcw" hidden>Refund worth <input id="pc" type="number" min="1" max="100" step="5" value="70" style="width:70px">%</label>
 <label>Shortest odds <select id="pn"><option value="1.2">−500</option><option value="1.333">−300</option><option value="1.5" selected>−200</option><option value="1.667">−150</option><option value="2">+100</option></select></label>
 <label>Longest odds <select id="px"><option value="4">+300</option><option value="7" selected>+600</option><option value="11">+1000</option></select></label></div>
 <p class="small muted" id="pexp" style="max-width:780px"></p><div id="pt"></div>`;
 const EXP={bonus:"A winning bonus bet pays only the profit, not the bonus itself, so the best use is the bet where <i>chance of winning × payout</i> is highest. \"Keeps\" is the share of the bonus you'd expect to turn into cash: 65–75% is a good use; a −110 coin flip keeps only about 45%.",
  boost:"A profit boost raises the payout on one bet. Its value is the boosted payout times the fair chance of winning, minus your stake. Longer odds get more from a boost, and a bet that's already +EV gets the most. Check which bets your boost is allowed on. For DraftKings' own boosted-odds specials, use the Boosts tab.",
  nosweat:"If a no-sweat bet loses, the book refunds the stake as a bonus bet. \"Refund worth\" is what that bonus bet is worth to you in cash (about 70% if you use it on a top pick in Bonus bet mode). Longer odds use the insurance more, because they lose more often."};
 const dr=()=>{const mode=$("#pm").value,bk=$("#pb").value,amt=parseFloat($("#pa").value)||0,boost=(parseFloat($("#pbo").value)||0)/100,c=(parseFloat($("#pc").value)||0)/100,mx=parseFloat($("#px").value),mn=parseFloat($("#pn").value)-1e-9;
  $("#pbw").hidden=mode!=="boost";$("#pcw").hidden=mode!=="nosweat";$("#pal").textContent=mode==="bonus"?"Bonus":"Stake";$("#pexp").innerHTML=EXP[mode];
  const score=r=>mode==="bonus"?r.conv:mode==="boost"?r.fair_p*(1+(r.price-1)*(1+boost))-1:r.fair_p*(r.price-1)-(1-r.fair_p)*(1-c);
  const seen=new Set(),rows=P.filter(r=>r.book===bk&&r.price<=mx&&r.price>=mn).map(r=>({...r,sc:score(r)})).sort((a,b)=>b.sc-a.sc).filter(r=>{const k=sideKey(r);if(seen.has(k))return false;seen.add(k);return true}).slice(0,20);
  const head=mode==="bonus"?`<th class="num">Win chance</th><th class="num">Pays if it wins</th><th class="num">Keeps</th><th class="num">Expected cash</th>`
   :mode==="boost"?`<th class="num">Boosted price</th><th class="num">Win chance</th><th class="num">Value</th><th class="num">Expected profit</th>`
   :`<th class="num">Win chance</th><th class="num">Refund if it loses</th><th class="num">Value</th><th class="num">Expected profit</th>`;
  $("#pt").innerHTML=rows.length?`<table class="resp"><thead><tr><th>Start</th><th>Game</th><th>Bet</th><th class="num">Price</th>${head}</tr></thead><tbody>${rows.map((r,i)=>{
   const top=i<3?"pos":"";let cells;
   if(mode==="bonus")cells=`<td class="num" data-l="Win chance">${pct(r.fair_p)}</td><td class="num" data-l="Pays">${money(amt*(r.price-1))}</td><td class="num" data-l="Keeps"><span class="pill ${top}">${pct(r.sc,0)}</span>${r.edge>0?'<div class="small muted">also +EV</div>':""}</td><td class="num" data-l="Expected cash"><b>${money(amt*r.sc)}</b></td>`;
   else if(mode==="boost")cells=`<td class="num" data-l="Boosted">${am(1+(r.price-1)*(1+boost))}</td><td class="num" data-l="Win chance">${pct(r.fair_p)}</td><td class="num" data-l="Value"><span class="pill ${r.sc>0?top||"pos":"neg"}">${spct(r.sc)}</span></td><td class="num" data-l="Expected profit"><b>${money(amt*r.sc)}</b></td>`;
   else cells=`<td class="num" data-l="Win chance">${pct(r.fair_p)}</td><td class="num" data-l="Refund">${pct(1-r.fair_p,0)} chance</td><td class="num" data-l="Value"><span class="pill ${r.sc>0?top||"pos":"neg"}">${spct(r.sc)}</span></td><td class="num" data-l="Expected profit"><b>${money(amt*r.sc)}</b></td>`;
   return `<tr><td data-l="Start">${t(r.start)}<div class="small muted">${esc(r.league||"")}</div></td><td data-l="Game">${game(r)}</td><td data-l="Bet">${bet(r)}</td><td class="num" data-l="Price"><b>${am(r.price)}</b></td>${cells}</tr>`}).join("")}</tbody></table>
   <p class="small muted">From the last scan: game lines with reliable fair prices, leaving out part-game winner bets (they can end tied) and anything that looks mispriced. Check the price on the book first; if it has moved, the ranking may have changed.</p>`
   :`<div class="empty">Nothing at this book within these odds.</div>`};
 ["#pm","#pb","#pa","#pbo","#pc","#pn","#px"].forEach(x=>$(x).addEventListener("input",dr));dr()}
function parseOdds(s){s=String(s||"").trim().replace(/[−–]/g,"-");if(!s)return null;const a=parseFloat(s.replace(/[^\d+\-.]/g,""));if(isNaN(a))return null;
 if(/^[+-]/.test(s)||Math.abs(a)>=100){if(Math.abs(a)<100)return null;return a>0?1+a/100:1+100/-a}return a>1?a:null}
function boostsTab(){const B=D.boosts||{legs:[],games:[]};
 if(!B.legs.length){$("#boosts").innerHTML=`<div class="empty">No bets to check boosts against yet. Run a scan; this tab uses its prices.</div>`;return}
 const G=B.games,L=B.legs,sel=[],BKS=B.books||[B.book];let bk=B.book;const BN=()=>BK[bk]||bk;
 $("#boosts").innerHTML=`<p class="small muted" style="max-width:800px">Check a sportsbook's odds boost. Pick the book, add each leg of the boost (search a team, player or bet), then type the boosted odds. The win chance comes from the sharp book's fair prices in the last scan, so it's only as current as that scan. Games that have started aren't listed.</p>
 <div class="filters"><label>Book <select id="bbk">${BKS.map(b=>`<option value="${esc(b)}"${b===bk?" selected":""}>${esc(BK[b]||b)}</option>`).join("")}</select></label><label>Find a leg <input id="bq" type="search" placeholder="e.g. Gibbs, Lakers, over 220" style="width:230px"></label><label><input id="bpr" type="checkbox" checked> player props</label></div>
 <div id="br"></div><h3 style="margin-top:14px">Your boost</h3><div id="bs"></div>
 <div class="filters"><label>Boosted odds <input id="bo" placeholder="+400" style="width:80px" inputmode="text"></label><label>Max wager $<input id="bm" type="number" min="1" value="25" style="width:70px"></label></div><div id="bv"></div>`;
 const legRow=(x,i,btn)=>{const g=G[x[0]];return `<tr><td data-l="Start">${t(g.s)}<div class="small muted">${esc(g.l||"")}</div></td><td data-l="Game">${esc(g.n)}</td><td data-l="Bet">${esc(x[1])}${x[5]?' <span class="pill">prop</span>':""}${x[4]?' <span class="pill neg">low confidence</span>':""}</td><td class="num" data-l="${esc(BN())}">${x[3][bk]?am(x[3][bk]):'<span class="muted">not offered</span>'}</td><td class="num" data-l="Fair">${am(1/x[2])}<div class="small muted">${pct(x[2])}</div></td><td>${btn(i)}</td></tr>`};
 const head=()=>`<thead><tr><th>Start</th><th>Game</th><th>Bet</th><th class="num">${esc(BN())}</th><th class="num">Fair</th><th></th></tr></thead>`;
 const search=()=>{const q=$("#bq").value.toLowerCase().split(/\s+/).filter(Boolean),pr=$("#bpr").checked;
  if(!q.length){$("#br").innerHTML=`<p class="small muted">${L.length} bets from ${G.length} games to search.</p>`;return}
  const hits=[];for(let i=0;i<L.length&&hits.length<30;i++){const x=L[i];if(x[5]&&!pr)continue;const h=(x[1]+" "+G[x[0]].n+" "+(G[x[0]].l||"")).toLowerCase();if(q.every(w=>h.includes(w)))hits.push(i)}
  $("#br").innerHTML=hits.length?`<div style="overflow-x:auto"><table class="resp">${head()}<tbody>${hits.map(i=>legRow(L[i],i,i=>sel.includes(i)?'<span class="small muted">added</span>':`<button data-add="${i}">Add</button>`)).join("")}</tbody></table></div>${hits.length===30?'<p class="small muted">First 30 matches: add a word to narrow it down.</p>':""}`:`<div class="empty">No match. Try fewer words, or the bet may not be priced by the sharp book.</div>`;
  $("#br").querySelectorAll("[data-add]").forEach(b=>b.onclick=()=>{const i=+b.dataset.add;if(!sel.includes(i)&&sel.length<8)sel.push(i);search();calc()})};
 const calc=()=>{
  $("#bs").innerHTML=sel.length?`<div style="overflow-x:auto"><table class="resp">${head()}<tbody>${sel.map(i=>legRow(L[i],i,i=>`<button data-rm="${i}">Remove</button>`)).join("")}</tbody></table></div>`:`<p class="small muted">No legs yet. Search above and tap Add.</p>`;
  $("#bs").querySelectorAll("[data-rm]").forEach(b=>b.onclick=()=>{sel.splice(sel.indexOf(+b.dataset.rm),1);search();calc()});
  const dec=parseOdds($("#bo").value),mw=parseFloat($("#bm").value)||0,S=D.settings;
  if(!sel.length){$("#bv").innerHTML="";return}
  const legs=sel.map(i=>L[i]),p=legs.reduce((a,x)=>a*x[2],1),reg=legs.every(x=>x[3][bk])?legs.reduce((a,x)=>a*x[3][bk],1):null;
  const games=legs.map(x=>x[0]),sgp=new Set(games).size<games.length,low=legs.some(x=>x[4]);
  let h=`<p>Fair chance it hits: <b>${pct(p)}</b>, so the fair odds are <b>${am(1/p)}</b>. The boost is +EV only if it pays <b>better than ${am(1/p)}</b>.`+(legs.length>1&&!sgp&&reg?` A regular ${esc(BN())} parlay of these legs would pay about ${am(reg)}.`:"")+(legs.some(x=>!x[3][bk])?` <span class="small muted">Some legs aren't in ${esc(BN())}'s regular markets; that's fine for a boost, since the win chance comes from the sharp book.</span>`:"")+`</p>`;
  if(dec){const ev=p*dec-1,cap=legs.length>1?0.01:S.max_stake_pct,k=Math.max(0,ev/(dec-1))*S.kelly_multiplier,stake=Math.min(roundStake(S.bankroll*Math.min(k,cap)),mw||Infinity);
   h+=`<p><span class="pill ${ev>0?"pos":"neg"}" style="font-size:1.05em">${spct(ev)}</span> at ${am(dec)}: `+(ev>0?`worth it. Expected profit about <b>${money(ev*Math.max(stake,0))}</b> on a <b>${money(stake)}</b> bet`+(stake>=mw&&mw?" (the max wager)":"")+`, but it still loses ${pct(1-p,0)} of the time.`:`skip it. Even boosted, it pays less than the bet is worth: you'd lose about ${money(-ev*(mw||25))} per ${money(mw||25)} on average.`)+`</p>`}
  else h+=`<p class="small muted">Type the boosted odds, like +400, to see if it's worth it.</p>`;
  if(sgp)h+=`<p class="small"><b>Same-game legs:</b> these results are linked, so the real chance can be far from this estimate. Legs that go together (a player scoring and his team winning, a team winning and the over) make it likelier than shown. Legs that pull against each other make it less likely. Treat the verdict as rough.</p>`;
  if(low)h+=`<p class="small"><b>Low-confidence leg:</b> the sharp book's price on it has a big margin or a low limit, so its fair chance is less certain.</p>`;
  h+=`<p class="small muted">Assumes every leg's fair price from the last scan (${D.last_scan?ago(D.last_scan.ts):"?"}) still holds. Lineup news since then can change it. Stakes are ${S.kelly_multiplier}× Kelly, capped at ${pct(legs.length>1?0.01:S.max_stake_pct,0)} of your bankroll and the max wager. Not financial advice.</p>`;
  $("#bv").innerHTML=h};
 $("#bbk").addEventListener("change",e=>{bk=e.target.value;search();calc()});$("#bq").addEventListener("input",search);$("#bpr").addEventListener("change",search);$("#bo").addEventListener("input",calc);$("#bm").addEventListener("input",calc);search();calc()}
function planTab(){const P=(D.promos||[]).filter(r=>new Date(r.start)>new Date());
 if(!P.length){$("#plan").innerHTML=`<div class="empty">No upcoming games to plan with. Run a scan; this tab uses its prices.</div>`;return}
 const books=[...new Set(P.map(r=>r.book))];const def=books.includes("fanatics")?"fanatics":books[0];
 $("#plan").innerHTML=`<p class="small muted" style="max-width:800px">Tell it what bonus you have, and it builds a set of bets (one per game, so they're independent) with about the chance of cashing you pick, keeping as much of the bonus's value as it can. Prices are from the last scan (${D.last_scan?ago(D.last_scan.ts):"?"}); check each one on the bet slip.</p>
 <div class="filters"><label>Book <select id="bpb">${books.map(b=>`<option value="${esc(b)}"${b===def?" selected":""}>${esc(BK[b]||b)}</option>`).join("")}</select></label>
 <label>Kind <select id="bpk"><option value="bonus">Bonus bets / FanCash (stake not returned)</option><option value="credit">Site credit (stake returned, bet it once)</option></select></label>
 <label>It comes as <select id="bpf"><option value="split">one amount I can split</option><option value="fixed">fixed bonus bets</option></select></label>
 <label id="bpaw">Amount $<input id="bpa" type="number" min="1" step="0.01" value="${D.bonus_amount||25}" style="width:80px"></label>
 <label id="bpmw">Up to <select id="bpm">${[1,2,3,4,5,6].map(n=>`<option${n===4?" selected":""}>${n}</option>`).join("")}</select> bets</label>
 <label id="bpnw" hidden><input id="bpn" type="number" min="1" max="6" value="2" style="width:50px"> bets of $<input id="bpe" type="number" min="1" step="0.01" value="25" style="width:70px"> each</label>
 <label>Chance to cash <select id="bpt">${[30,40,50,60,70,80].map(n=>`<option value="${n/100}"${n===50?" selected":""}>about ${n}%</option>`).join("")}</select></label></div>
 <div id="bpo"></div>`;
 const run=()=>{const bk=$("#bpb").value,kind=$("#bpk").value,fixed=$("#bpf").value==="fixed",tg=parseFloat($("#bpt").value);
  $("#bpaw").hidden=fixed;$("#bpmw").hidden=fixed;$("#bpnw").hidden=!fixed;
  const n=fixed?Math.max(1,Math.min(6,parseInt($("#bpn").value)||1)):0,each=parseFloat($("#bpe").value)||0,amt=fixed?n*each:(parseFloat($("#bpa").value)||0),mx=fixed?n:parseInt($("#bpm").value);
  if(!(amt>0)){$("#bpo").innerHTML="";return}
  // value per $1 staked: bonus bets pay profit only; site credit returns the stake on a win
  const val=r=>kind==="bonus"?r.fair_p*(r.price-1):r.fair_p*r.price;
  // per game keep a spread of prices (short, middle, long) so the search can hit any target chance
  const byG={};P.filter(r=>r.book===bk).forEach(r=>{(byG[r.fixture_id]=byG[r.fixture_id]||[]).push(r)});
  let C=[];Object.values(byG).forEach(rs=>{rs.sort((a,b)=>val(b)-val(a));const pick=[rs[0]];
   [[0.55,1],[0.3,0.55],[0.1,0.3]].forEach(([lo,hi])=>{const x=rs.find(r=>r.fair_p>=lo&&r.fair_p<hi);if(x&&!pick.includes(x))pick.push(x)});C.push(...pick)});
  C.sort((a,b)=>val(b)-val(a));C=C.slice(0,36);
  if(!C.length){$("#bpo").innerHTML=`<div class="empty">No bets at ${esc(BK[bk]||bk)} in the last scan.</div>`;return}
  const G=new Set(C.map(r=>r.fixture_id)).size,kmax=Math.min(mx,G);
  let best=null,bestVal=null;const sizes=fixed?[kmax]:[...Array(kmax).keys()].map(i=>i+1);
  const score=(cmb)=>{const k=cmb.length,st=fixed?each:amt/k;let miss=1,ev=0;cmb.forEach(r=>{miss*=1-r.fair_p;ev+=st*val(r)});return {cmb,hit:1-miss,ev,st}};
  const consider=(o)=>{if(!bestVal||o.ev>bestVal.ev)bestVal=o;const d=Math.abs(o.hit-tg),bd=best?Math.abs(best.hit-tg):9;
   if(!best||(d<=0.04&&bd<=0.04?o.ev>best.ev:d<bd-1e-9))best=o};
  let count=0;const rec=(start,cmb,games,k)=>{if(count>200000)return;if(cmb.length===k){count++;consider(score(cmb.slice()));return}
   for(let i=start;i<C.length;i++){const r=C[i];if(games.has(r.fixture_id))continue;games.add(r.fixture_id);cmb.push(r);rec(i+1,cmb,games,k);cmb.pop();games.delete(r.fixture_id)}};
  sizes.forEach(k=>{count=0;rec(0,[],new Set(),k)});
  const show=(o)=>{const rows=o.cmb.slice().sort((a,b)=>String(a.start).localeCompare(String(b.start))).map(r=>{const[l,sub]=betLabel(r);
    const win=kind==="bonus"?o.st*(r.price-1):o.st*r.price;
    return `<tr><td><b>${esc(l)}</b><div class="small muted">${esc(sub)} · ${game(r)} · ${t(r.start)}</div></td><td class="num">${am(r.price)}</td><td class="num">${money(o.st)}</td><td class="num">${pct(r.fair_p,0)}</td><td class="num">${money(win)}</td></tr>`}).join("");
   let two=0;if(o.cmb.length>1){// chance of 2+ hits
    let dp=[1];o.cmb.forEach(r=>{const nx=Array(dp.length+1).fill(0);dp.forEach((v,j)=>{nx[j]+=v*(1-r.fair_p);nx[j+1]+=v*r.fair_p});dp=nx});two=1-dp[0]-dp[1]}
   return `<div style="overflow-x:auto"><table><thead><tr><th>Bet</th><th class="num">Odds</th><th class="num">Stake</th><th class="num">Fair chance</th><th class="num">Cash if it wins</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p><b>Chance at least one cashes: ${pct(o.hit,0)}</b>${o.cmb.length>1?` (two or more: ${pct(two,0)})`:""}. Expected cash back: <b>${money(o.ev)}</b>, ${pct(o.ev/(o.st*o.cmb.length),0)} of the ${money(o.st*o.cmb.length)}.${kind==="credit"?" Site credit's value includes the stake you get back on a win.":" If they all lose you get nothing, but nothing of yours is lost either."}</p>`};
  if(!best){$("#bpo").innerHTML=`<div class="empty">No plan found.</div>`;return}
  const used=fixed?best.cmb.length*each:amt;
  let h=`<h3 style="margin-top:12px">Your plan: about ${pct(tg,0)} to cash</h3>`+(fixed&&n>G?`<p class="small">Only ${G} game${G>1?"s":""} left at ${esc(BK[bk]||bk)} in the last scan, so this uses ${G} of your ${n} bonus bets; save the rest for a later scan.</p>`:"")+show(best);
  if(bestVal&&bestVal!==best&&bestVal.ev>best.ev*1.03)h+=`<p class="small muted">For comparison, the most valuable plan cashes ${pct(bestVal.hit,0)} of the time and is worth ${money(bestVal.ev)} on average (${pct(bestVal.ev/used,0)}): a higher chance to cash costs some value, because shorter odds pay less on a win.</p>`;
  if(kind==="bonus"&&tg>=0.7)h+=`<p class="small muted">Bonus bets keep the least value on short odds: at a ${pct(tg,0)} target expect to keep around half the bonus.</p>`;
  h+=`<p class="small muted">Place each bet separately (not as a parlay)${fixed?"":best.cmb.length>1?`, splitting the bonus into ${best.cmb.length} equal pieces`:""}. Not financial advice.</p>`;
  $("#bpo").innerHTML=h};
 ["#bpb","#bpk","#bpf","#bpa","#bpm","#bpn","#bpe","#bpt"].forEach(id=>{$(id).addEventListener("change",run);$(id).addEventListener("input",run)});run()}
function parlaysTab(){
 const fee=new Set(D.fee_books||[]);
 // +EV legs: the board's main pick per side, reliable fair price, not suspicious
 const evLegs=groupRows(D.board.filter(r=>!r.suspicious&&!fee.has(r.book))).map(g=>g.p)
  .map(r=>({book:r.book,fixture_id:r.fixture_id,price:r.last_price,fair_p:r.last_fair_p,edge:r.last_edge,flag_id:r.flag_id,src:r,prop:isProp(r),low:lowConf(r),start:r.start}));
 // for boosts, near-fair legs also work: the promo pool (game lines, reliable fair prices)
 const poolLegs=(D.promos||[]).map(r=>({book:r.book,fixture_id:r.fixture_id,price:r.price,fair_p:r.fair_p,edge:r.edge,flag_id:null,src:r,prop:false,start:r.start}));
 const likelyLegs=(D.likely||[]).map(r=>({book:r.book,fixture_id:r.fixture_id,price:r.price,fair_p:r.fair_p,edge:r.edge,flag_id:null,src:r,prop:isProp(r),low:false,start:r.start}));
 const books=[...new Set([...evLegs,...poolLegs,...likelyLegs].map(l=>l.book))];
 if(!books.length){$("#parlays").innerHTML=`<div class="empty">No legs to build parlays from yet. Run a scan.</div>`;return}
 const def=books.includes("draftkings")?"draftkings":books[0];
 $("#parlays").innerHTML=`<div class="filters"><label>Find <select id="qm"><option value="likely">Most likely to hit</option><option value="ev">+EV parlays</option><option value="boost">Best use of a parlay boost</option></select></label>
 <label>Book <select id="qb">${books.map(b=>`<option${b===def?" selected":""}>${esc(b)}</option>`).join("")}</select></label>
 <label>Legs <select id="qn"><option>2</option><option selected>3</option><option>4</option><option>5</option><option>6</option></select></label>
 <label id="qtw">Pays at least <select id="qtg"><option value="2">+100</option><option value="2.5" selected>+150</option><option value="3">+200</option><option value="4">+300</option><option value="6">+500</option></select></label>
 <label id="qbw" hidden>Boost <input id="qbo" type="number" min="1" step="5" value="30" style="width:70px">%</label>
 <label><input id="qp" type="checkbox"> include player props</label><label id="qcw"><input id="qc" type="checkbox"> include low-confidence legs</label></div>
 <p class="small muted" id="qexp" style="max-width:800px"></p><div id="qt"></div>`;
 const EXP={likely:"Parlays with the highest chance of hitting that still pay at least your target, at one book, every leg from a different game. Chances use the fair price, not the book's. To get the most win rate for the payout, it picks legs where the book takes the smallest cut. A parlay still pays the book's cut on every leg, so the expected cost is shown too.",
  ev:"Parlays built only from bets the scanner rates +EV with a reliable fair price, at one book, every leg from a different game so the results aren't linked. The edges multiply: two +3% legs make about a +6% parlay. But the parlay loses far more often than any leg, so stakes are small.",
  boost:"A parlay boost raises the profit on the whole parlay, so legs don't need to be +EV on their own: the boost can cover the book's cut. These use near-fair legs with reliable prices, every leg from a different game. Check which parlays your boost allows (often a minimum number of legs or minimum odds)."};
 function combos(arr,k,start=0,cur=[],out=[]){if(cur.length===k){out.push(cur.slice());return out}
  for(let i=start;i<arr.length&&out.length<40000;i++){if(cur.some(c=>c.fixture_id===arr[i].fixture_id))continue;cur.push(arr[i]);combos(arr,k,i+1,cur,out);cur.pop()}return out}
 const dr=()=>{$("#qtw").hidden=$("#qm").value!=="likely";$("#qcw").hidden=$("#qm").value==="likely";if($("#qm").value==="likely")return drLikely();const mode=$("#qm").value,bk=$("#qb").value,k=+$("#qn").value,b=mode==="boost"?(parseFloat($("#qbo").value)||0)/100:0,props=$("#qp").checked,lowOk=$("#qc").checked;
  $("#qbw").hidden=mode!=="boost";$("#qexp").textContent=EXP[mode];
  let legs=(mode==="ev"?evLegs:[...evLegs,...poolLegs]).filter(l=>l.book===bk&&(props||!l.prop)&&(lowOk||!l.low));
  const seen=new Set();legs=legs.filter(l=>{const k2=sideKey(l.src);if(seen.has(k2))return false;seen.add(k2);return true});
  legs.sort((x,y)=>y.edge-x.edge);legs=legs.slice(0,mode==="ev"?40:30);
  const P=combos(legs,k).map(c=>{const p=c.reduce((a,l)=>a*l.fair_p,1),D0=c.reduce((a,l)=>a*l.price,1),Db=1+(D0-1)*(1+b);
   return {c,p,D0,Db,edge:p*Db-1}}).filter(x=>x.edge>0).sort((x,y)=>y.edge-x.edge).slice(0,15);
  if(!P.length){const ng=new Set(legs.map(l=>l.fixture_id)).size,hid=evLegs.filter(l=>l.book===bk&&l.low&&!lowOk&&(props||!l.prop)).length;
   $("#qt").innerHTML=`<div class="empty">${mode==="ev"?`No ${k}-leg +EV parlays at ${esc(bk)} right now. A parlay needs ${k} +EV bets from ${k} different games at the same book; ${esc(bk)} has ${legs.length} +EV bet${legs.length===1?"":"s"} across ${ng} game${ng===1?"":"s"}.${hid?` Ticking "include low-confidence legs" adds ${hid} more.`:""} Try fewer legs, another book, or the next scan.`:`Nothing found with this boost. Try a bigger boost or fewer legs.`}</div>`;return}
  const S=D.settings,cap=Math.min(S.max_stake_pct,.01);
  $("#qt").innerHTML=P.map((x,i)=>{const kelly=Math.max(0,x.edge/(x.Db-1))*S.kelly_multiplier,stake=roundStake(S.bankroll*Math.min(kelly,cap));
   const legRows=x.c.map(l=>`<tr><td><b>${esc((l.src.player_name?l.src.player_name+" ":"")+betLabel(l.src)[0])}</b>${partial(l.src)?' <span class="pill warnp">part of game</span>':""}${l.low?' <span class="pill warnp">low confidence</span>':""}<div class="small muted">${esc(betLabel(l.src)[1])} · ${game(l.src)} · ${t(l.start)}${l.flag_id?` · ID ${l.flag_id}`:""}</div></td>
    <td class="num">${am(l.price)}</td><td class="num">${pct(l.fair_p)}</td><td class="num ${l.edge>0?"edge":"muted"}">${spct(l.edge)}</td></tr>`).join("");
   return `<div class="card" style="margin-bottom:12px"><div class="fh"><div><b>${k}-leg parlay at ${esc(bk)}</b> <span class="small muted">#${i+1}</span></div><span class="edge">${spct(x.edge)}</span></div>
   <div class="kv" style="margin:8px 0"><div><span>Chance it hits</span><b>${pct(x.p)}</b><div class="small muted">1 in ${(1/x.p).toFixed(1)}</div></div><div><span>Price</span><b>${am(x.Db)}</b>${b?`<div class="small muted">boosted from ${am(x.D0)}</div>`:""}</div><div><span>Fair price</span>${am(1/x.p)}</div><div><span>Stake</span>${stakeTxt(stake)}<div class="small muted">wins ${money(stake*(x.Db-1))}</div></div></div>
   <div style="overflow-x:auto"><table><thead><tr><th>Leg</th><th class="num">Price</th><th class="num">Fair chance</th><th class="num">Edge</th></tr></thead><tbody>${legRows}</tbody></table></div></div>`}).join("")+
   `<p class="small muted">Price assumes the book multiplies the legs' prices, the usual way for legs from different games; check the parlay price on the slip matches. Stakes are ${S.kelly_multiplier}× Kelly capped at ${pct(cap,0)} of your bankroll, lower than for single bets because parlays swing much more. Every leg must still be at the listed price when you place it.</p>`};
 function drLikely(){const bk=$("#qb").value,k=+$("#qn").value,T=+$("#qtg").value,props=$("#qp").checked;
  $("#qexp").textContent=EXP.likely;$("#qbw").hidden=true;
  let legs=likelyLegs.filter(l=>l.book===bk&&(props||!l.prop)).sort((x,y)=>y.edge-x.edge).slice(0,k>=5?26:k===4?34:45);
  // best combination per probability, subject to payout >= target; legs from different games
  const best=[];let n=0;
  const go=(start,cur,p,D)=>{if(n>800000)return;if(cur.length===k){n++;if(D>=T){best.push({c:cur.slice(),p,D});if(best.length>400){best.sort((a,b)=>b.p-a.p);best.length=150}}return}
   for(let i=start;i<legs.length;i++){const l=legs[i];if(cur.some(c=>c.fixture_id===l.fixture_id))continue;cur.push(l);go(i+1,cur,p*l.fair_p,D*l.price);cur.pop()}};
  go(0,[],1,1);
  best.sort((a,b)=>b.p-a.p||b.p*b.D-a.p*a.D);
  const seenSet=new Set(),P=[];
  for(const x of best){const key=x.c.map(l=>l.fixture_id).sort().join("|");if(seenSet.has(key))continue;seenSet.add(key);P.push(x);if(P.length>=12)break}
  if(!P.length){$("#qt").innerHTML=`<div class="empty">No ${k}-leg parlay at ${esc(bk)} pays ${am(T)} or more from these legs. Try more legs or a lower payout.</div>`;return}
  $("#qt").innerHTML=P.map((x,i)=>{const edge=x.p*x.D-1;
   const legRows=x.c.map(l=>`<tr><td><b>${esc((l.src.player_name?l.src.player_name+" ":"")+betLabel(l.src)[0])}</b>${l.prop?' <span class="pill warnp">prop</span>':""}<div class="small muted">${esc(betLabel(l.src)[1])} · ${game(l.src)} · ${t(l.start)}</div></td>
    <td class="num">${am(l.price)}</td><td class="num"><b>${pct(l.fair_p,0)}</b></td></tr>`).join("");
   return `<div class="card" style="margin-bottom:12px"><div class="fh"><div><b>${k}-leg parlay at ${esc(bk)}</b> <span class="small muted">#${i+1}</span></div><span class="edge" style="color:var(--ink)">${pct(x.p)} to hit</span></div>
   <div class="kv" style="margin:8px 0"><div><span>Chance it hits</span><b>${pct(x.p)}</b><div class="small muted">1 in ${(1/x.p).toFixed(1)}</div></div><div><span>Price</span><b>${am(x.D)}</b><div class="small muted">$10 wins $${(10*(x.D-1)).toFixed(2)}</div></div><div><span>Fair price</span>${am(1/x.p)}</div>
   <div><span>Expected cost</span>${edge>=0?`<span class="edge">${spct(edge)}</span>`:`${money(-10*edge)}<div class="small muted">per $10 bet</div>`}</div></div>
   <div style="overflow-x:auto"><table><thead><tr><th>Leg</th><th class="num">Price</th><th class="num">Chance</th></tr></thead><tbody>${legRows}</tbody></table></div></div>`}).join("")+
   `<p class="small muted">Chances come from the sharp book's prices with the margin removed. "Expected cost" is what the book's cut takes on average, per $10. These are the likeliest parlays for the payout, not +EV ones, so a run of losses is still normal. Check each leg's price and that the slip's parlay price matches before betting.</p>`}
 ["#qm","#qb","#qn","#qbo","#qp","#qc","#qtg"].forEach(x=>$(x).addEventListener("input",dr));dr()}
function roundStake(x){const r=D.stake_round||1;return Math.max(0,Math.floor(x/r+1e-9)*r)}
function stakeTxt(x){return x==null?"–":"$"+(x%1?x.toFixed(2):x.toFixed(0))}
function money(x){return x==null||isNaN(x)?"–":(x<0?"−$":"$")+Math.abs(x).toFixed(2)}
function myBets(){const m=D.mybets;if(!m||!m.n)return `<h2>My bets</h2><div class="empty">No bets logged yet. Use the "EV Bets" shortcut (or <code>evscan.bat bets</code>) to log bets you place by their board ID; results and closing line value show up here.</div>`;
 let h=`<h2>My bets</h2><div class="cards"><div class="card"><div class="k">Bets logged</div><div class="v">${m.n}</div><div class="small muted">${m.open} open</div></div>
 <div class="card"><div class="k">Cash profit</div><div class="v" style="color:var(${m.profit>=0?"--pos":"--neg"})">${money(m.profit)}</div><div class="small muted">${m.cash_n} settled · ROI ${m.roi==null?"–":spct(m.roi)}</div></div>
 <div class="card"><div class="k">Expected profit</div><div class="v">${money(m.expected)}</div><div class="small muted">what the edges predicted for the same bets</div></div>
 <div class="card"><div class="k">Your CLV</div><div class="v">${m.clv==null?"–":spct(m.clv,2)}</div><div class="small muted">${m.clv_n} cash bets graded</div></div>
 ${m.bonus_n?`<div class="card"><div class="k">Bonus bets</div><div class="v">${money(m.bonus_cash)}</div><div class="small muted">cash from ${money(m.bonus_used)} in bonus bets</div></div>`:""}</div>
 <p class="small muted">Profit swings a lot over a few dozen bets; CLV and expected profit settle much sooner. If your CLV stays positive, the luck evens out.</p>
 <table class="resp"><thead><tr><th>#</th><th>Bet</th><th>Book</th><th class="num">Price</th><th class="num">Stake</th><th>Result</th><th class="num">Profit</th><th class="num">CLV</th></tr></thead><tbody>${
 m.bets.slice(0,50).map(b=>`<tr><td data-l="#">${b.bet_id}</td><td data-l="Bet"><b>${esc(b.label)}</b><div class="small muted">${esc(b.game)} · ${t(b.start)}</div></td><td data-l="Book">${esc(b.book)}</td>
 <td class="num" data-l="Price">${am(b.price)}</td><td class="num" data-l="Stake">${money(b.stake)}${b.is_bonus?' <span class="pill warnp">bonus</span>':""}</td>
 <td data-l="Result">${b.result?esc(b.result):'<span class="muted">open</span>'}</td><td class="num" data-l="Profit">${b.profit==null?"–":money(b.profit)}</td>
 <td class="num" data-l="CLV">${b.clv==null?"–":`<span class="pill ${b.clv>0?"pos":"neg"}">${spct(b.clv)}</span>`}</td></tr>`).join("")}</tbody></table>`;
 return h}
function arbsTab(){const A=D.arbs||[],T=D.arb_total;
 let h=`<p class="small muted">Bets on every side of one market, split across books so you profit whatever happens. Stakes shown for $${T} total. Prices are from the last scan; check every leg before betting any of them.</p>`;
 if(!A.length){$("#arbs").innerHTML=h+`<div class="empty">No arbitrage in the last scan. They're rare between US books and usually last minutes.</div>`;return}
 h+=A.map(a=>{const tot=T,ret=tot*(1+a.profit);
  const legs=a.legs.map(l=>{const st=tot*l.share;const nm=a.market_type&&String(a.market_type).startsWith("teamtotals")||a.market_type==="totals"?`${l.outcome_name} ${a.handicap}`:a.market_type==="spreads"?(()=>{const v=l.outcome_name==="2"?-a.handicap:a.handicap;return team(a,l.outcome_name)+" "+(v>0?"+":"")+v})():team(a,l.outcome_name);
   return `<tr><td><b>${esc(nm)}</b></td><td>${esc(l.book)}</td><td class="num"><b>${am(l.quoted)}</b></td><td class="num">$${st.toFixed(2)}</td><td class="num muted">$${(st*l.price).toFixed(2)}</td></tr>`}).join("");
  const w=a.warnings.map(x=>`<div class="note">${esc(x)}</div>`).join("");
  return `<div class="card" style="margin-bottom:12px"><div class="fh"><div><b>${esc(a.p1_name||"?")} vs ${esc(a.p2_name||"?")}</b>
  <div class="small muted">${t(a.start)} · ${esc(a.league||"")} · ${esc(a.market_name)}</div></div><span class="edge">${spct(a.profit,2)}</span></div>${w}
  <div style="overflow-x:auto;margin-top:8px"><table><thead><tr><th>Bet</th><th>Book</th><th class="num">Price</th><th class="num">Stake</th><th class="num">Returns</th></tr></thead><tbody>${legs}</tbody></table></div>
  <p class="small muted" style="margin:6px 0 0">Total $${tot.toFixed(0)} → about $${ret.toFixed(2)} back whichever side wins. Round stakes to the cent; seen ${ago(a.ts)}.</p></div>`}).join("");
 $("#arbs").innerHTML=h}
function soft(){const S=D.softness||[];if(!S.length)return"";
 return `<h2>How soft is each book? (last scan)</h2><p class="small muted">Every price each book offered on a market the sharp book prices confidently, compared with the fair price, after fees. A median near −2% to −5% is the normal cost of the book's margin; closer to zero means softer and more chances of a flag.</p>
 <div style="overflow-x:auto"><table><thead><tr><th>Book</th><th class="num">Prices compared</th><th class="num">Median vs fair</th><th class="num">Average vs fair</th><th class="num">Better than fair</th><th class="num">At least +${(D.settings.min_edge*100).toFixed(0)}%</th></tr></thead><tbody>${
 S.map(x=>`<tr><td>${esc(x.book)}</td><td class="num">${x.n}</td><td class="num"><b>${spct(x.median,2)}</b></td><td class="num">${spct(x.mean,2)}</td><td class="num">${pct(x.pos,1)}</td><td class="num">${pct(x.flag,1)}</td></tr>`).join("")}</tbody></table></div>`}
function grp(title,g){if(!g.length)return"";return `<h2>${title}</h2><div style="overflow-x:auto"><table><thead><tr><th>Group</th><th class="num">Flags</th><th class="num">Avg flagged edge</th>
 <th class="num">Avg CLV</th><th class="num">95% range</th><th class="num">Beat close</th></tr></thead><tbody>${g.map(x=>`<tr><td>${esc(x.group)}</td>
 <td class="num">${x.n}</td><td class="num">${spct(x.edge)}</td><td class="num"><span class="pill ${x.clv>0?"pos":"neg"}">${spct(x.clv,2)}</span></td>
 <td class="num muted">${x.n>=10?spct(x.lo)+" to "+spct(x.hi):"–"}</td><td class="num">${pct(x.beat,0)}</td></tr>`).join("")}</tbody></table></div>`}
function results(){const s=D.summary;
 let h=myBets()+`<h2>All flags</h2>`+`<div class="cards"><div class="card"><div class="k">Graded bets</div><div class="v">${s.n}</div><div class="small muted">${s.pending} waiting · ${s.no_close} no closing data</div></div>
 <div class="card"><div class="k">Avg closing line value</div><div class="v" style="color:var(${s.clv>0?"--pos":"--neg"})">${spct(s.clv,2)}</div><div class="small muted">95% range ${s.n>=10?spct(s.lo)+" to "+spct(s.hi):"–"}</div></div>
 <div class="card"><div class="k">Beat the close</div><div class="v">${pct(s.beat,0)}</div><div class="small muted">share of flags with CLV > 0</div></div>
 <div class="card"><div class="k">Avg edge when flagged</div><div class="v">${spct(s.edge)}</div><div class="small muted">compare with CLV: how much survives</div></div></div>`;
 if(s.n<100)h+=`<div class="note">With ${s.n} graded bets the average is still noisy. Treat it as a direction, not a verdict, until you have a few hundred.</div>`;
 if(s.n>=30&&s.lo>0)h+=`<div class="note" style="border-left-color:var(--pos)">The 95% range is above zero: flagged prices have, on average, beaten the sharp closing line.</div>`;
 h+=soft()+grp("Game lines vs player props",D.by_kind)+grp("By confidence",D.by_conf)+grp("By league",D.by_league)+grp("By book",D.by_book)+grp("By market type",D.by_type);
 if(D.graded.length)h+=`<h2>Recent graded flags</h2><table class="resp"><thead><tr><th>Start</th><th>Game</th><th>Bet</th><th>Book</th><th class="num">Flagged at</th><th class="num">Edge then</th><th class="num">Close fair</th><th class="num">CLV</th></tr></thead><tbody>${
 D.graded.slice(0,100).map(r=>`<tr><td data-l="Start">${t(r.start)}</td><td data-l="Game">${game(r)}</td><td data-l="Bet">${bet(r)}${r.suspicious?' <span class="pill warnp">suspicious</span>':""}</td><td data-l="Book">${esc(r.book)}</td>
 <td class="num" data-l="Flagged at">${am(r.first_price)}</td><td class="num" data-l="Edge then">${spct(r.first_edge)}</td><td class="num" data-l="Close fair">${am(1/r.close_fair_p)}</td>
 <td class="num" data-l="CLV"><span class="pill ${r.clv>0?"pos":"neg"}">${spct(r.clv)}</span></td></tr>`).join("")}</tbody></table>`;
 else h+=`<div class="empty">No graded flags yet. Each flag is graded once its game starts.</div>`;
 h+=`<p class="small muted">CLV = flagged price × sharp closing fair probability − 1. Duplicate books and lines on the same side count once (the best one), so the averages aren't inflated. Suspicious flags (edge above the sanity limit) are left out of the summary.</p>`;
 $("#results").innerHTML=h}
function about(){$("#about").innerHTML=`<div class="card" style="max-width:720px">
<p><b>Fair</b> is the sharp book's price with its margin removed (${esc(D.settings.devig_method)} method, books: ${esc(D.settings.sharp_books.join(", "))}).</p>
<p><b>Edge</b> = book price × fair probability − 1, the expected profit per dollar if the fair price is right.</p>
<p><b>Movement</b>: if the fair price has moved <i>toward</i> your bet since the scanner first saw the market, the sharp market agrees with you and the book may be about to adjust. Moving away often means the edge is closing.</p>
<p><b>Low confidence</b> means the sharp book's own margin on that market is above ${pct(D.settings.reliable_sharp_vig)} or its betting limit is under $${D.settings.low_sharp_limit}. Team totals and small-college markets often fall here: the sharp book cares less about them, so its "fair" price is a rougher guess. They are still logged and graded; the Results tab shows whether they hold up.</p>
<p><b>Player props</b> are priced the same way as game lines, against the sharp book's own prop prices, with their own confidence limits (margin up to ${pct(D.settings.prop_reliable_sharp_vig)}, limit at least $${D.settings.prop_low_sharp_limit}). They're marked "new" and left out of phone alerts until the Results tab shows they hold up. Check the player is playing, and that both books void the bet if he doesn't.</p>
<p><b>ok to</b> under a price is the worst price that still has at least a 1% edge. Prices often move right after a scan: if the app shows this price or better, the bet is still good; if it's worse, skip it. Each bet also shows how old the book's price was at the scan.</p>
<p><b>Probably gone</b> means the book's price hadn't changed in over an hour while the sharp line moved. Usually the book has already fixed it, or the odds feed is behind. <b>Feed behind</b> at the top means a whole book's feed looked stale at the last scan.</p>
<p><b>Check line</b> marks edges above the sanity limit. These are usually a mismatched line, a stale price or a market the book has already pulled.</p>
<p><b>Results</b> grade every flag against the sharp closing price. Consistently positive CLV is the best early evidence that the edges are real; win/loss records take thousands of bets to mean anything.</p>
<p class="muted small">Research tool only. It never places bets. Not financial advice; only bet what you can afford to lose.</p></div>`}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x===b));
 ["board","odds","parlays","promos","boosts","plan","arbs","results","about"].forEach(id=>$("#"+id).hidden=id!==b.dataset.t)});
sub();board();oddsTab();parlaysTab();promosTab();boostsTab();planTab();arbsTab();results();about();
if((D.settings.target_books||[]).filter(b=>!(D.fee_books||[]).includes(b)).length<2){const ab=document.querySelector('nav button[data-t="arbs"]');if(ab)ab.hidden=true}
</script></body></html>
"""
