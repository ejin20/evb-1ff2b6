"""Turns raw OddsPapi odds into fair prices and +EV flags. No network, no database.

Data shapes
- quotes:  {book: {fixture_id: {market_id: {outcome_id: {player_key: Quote}}}}}
- markets: {market_id: {"name", "type", "handicap", "period", "player_prop", "outcomes": {outcome_id: name}}}
- fixtures:{fixture_id: {"start_time": iso, ...}}
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import ev_math as em


def on_today(start: datetime, now: datetime, cfg: Dict[str, Any]) -> bool:
    """With same_day_only on, only games that start on today's date in the user's time zone count."""
    if not cfg.get("same_day_only"):
        return True
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(cfg.get("timezone") or "America/New_York")
    return start.astimezone(tz).date() == now.astimezone(tz).date()


@dataclass
class Quote:
    price: float                 # decimal odds as quoted
    active: bool = True
    max_stake: Optional[float] = None
    player_name: Optional[str] = None
    main_line: Optional[bool] = None
    changed_at: Optional[str] = None
    betslip: Optional[str] = None
    link: Optional[str] = None   # bookmaker fixture page


@dataclass
class Flag:
    fixture_id: str
    market_id: int
    outcome_id: int
    player_key: str
    book: str
    price: float          # effective decimal price after any fee
    quoted_price: float
    fair_p: float
    edge: float
    stake: float
    sharp_books: List[str]
    sharp_vig: float
    sharp_limit: Optional[float]
    suspicious: bool
    reasons: List[str] = field(default_factory=list)
    link: Optional[str] = None
    lag_note: str = ""    # set when the sharp book moved toward this bet and the book hasn't caught up
    confirm: str = ""     # "confirmed" / "disputed" by the second-opinion sharp book, "" if it doesn't price it
    confirm_note: str = ""
    price_age_min: Optional[float] = None   # minutes since the book last changed this price, at scan time
    worst_price: Optional[float] = None     # lowest decimal price that still has a small edge
    gone_note: str = ""   # set when the book's price is old and the sharp book has moved since


def feed_freshness(quotes: Dict[str, Any], now: datetime) -> Dict[str, Optional[float]]:
    """Minutes between the newest price change in each book's feed and `now`. A big number means the feed is behind."""
    out: Dict[str, Optional[float]] = {}
    for book, fxs in (quotes or {}).items():
        newest = None
        for mkts in fxs.values():
            for outs in mkts.values():
                for players in outs.values():
                    for q in players.values():
                        t = parse_iso(q.changed_at) if q.changed_at else None
                        if t is not None and (newest is None or t > newest):
                            newest = t
        out[book] = None if newest is None else max(0.0, (now - newest).total_seconds() / 60)
    return out


def worst_ok_price(fair_p: float, min_edge: float = 0.01) -> Optional[float]:
    """Lowest decimal price that still keeps `min_edge` at the fair chance."""
    if not fair_p or fair_p <= 0:
        return None
    return (1.0 + min_edge) / fair_p


@dataclass
class FairLine:
    fixture_id: str
    market_id: int
    player_key: str
    outcome_ids: List[int]
    probs: List[float]
    sharp_books: List[str]
    sharp_vig: float          # average overround of the sharp books used
    sharp_limit: Optional[float]
    sharp_changed: Optional[datetime] = None   # latest time a sharp price in this market changed


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        # Python < 3.11 cannot parse 6-digit fraction + offset in all forms; trim fraction
        if "." in s:
            head, tail = s.split(".", 1)
            off = ""
            for sign in ("+", "-"):
                if sign in tail:
                    frac, off = tail.split(sign, 1)
                    off = sign + off
                    break
            d = datetime.fromisoformat(head + off)
        else:
            raise
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ parsing
def parse_odds_payload(payload: Any, book: str) -> Tuple[Dict[str, Dict], Dict[str, Dict]]:
    """Parse an /v4/odds-by-tournaments response for one bookmaker.
    Returns (fixtures_meta, quotes_for_book)."""
    items = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    fixtures: Dict[str, Dict] = {}
    quotes: Dict[str, Dict] = {}
    for fx in items:
        if not isinstance(fx, dict) or "fixtureId" not in fx:
            continue
        fid = str(fx["fixtureId"])
        fixtures[fid] = {
            "fixture_id": fid, "sport_id": fx.get("sportId"), "tournament_id": fx.get("tournamentId"),
            "p1_id": fx.get("participant1Id"), "p2_id": fx.get("participant2Id"),
            "p1_name": fx.get("participant1Name"), "p2_name": fx.get("participant2Name"),
            "start_time": fx.get("startTime"), "true_start_time": fx.get("trueStartTime"),
            "status_id": fx.get("statusId"),
        }
        bo = (fx.get("bookmakerOdds") or {}).get(book)
        if not isinstance(bo, dict):
            continue
        if bo.get("suspended") or bo.get("bookmakerIsActive") is False:
            continue
        link = bo.get("fixturePath")
        per_fx: Dict[int, Dict] = {}
        for mid, m in (bo.get("markets") or {}).items():
            if not isinstance(m, dict) or m.get("marketActive") is False:
                continue
            per_m: Dict[int, Dict] = {}
            for oid, o in (m.get("outcomes") or {}).items():
                players = (o or {}).get("players") or {}
                for pk, q in players.items():
                    if not isinstance(q, dict):
                        continue
                    price = q.get("price")
                    try:
                        price = float(price)
                    except (TypeError, ValueError):
                        continue
                    per_m.setdefault(int(oid), {})[str(pk)] = Quote(
                        price=price, active=bool(q.get("active", True)), max_stake=_num(q.get("limit")),
                        player_name=q.get("playerName"), main_line=q.get("mainLine"),
                        changed_at=q.get("changedAt"), betslip=fix_link(q.get("betslip")), link=link)
            if per_m:
                per_fx[int(mid)] = per_m
        if per_fx:
            quotes[fid] = per_fx
    return fixtures, quotes


def fix_link(url: Optional[str]) -> Optional[str]:
    """Make a bet-slip link that opens the bet.
    - '#' in a bet ID is encoded, or the browser cuts the ID there ("this bet no longer exists").
    - DraftKings' old-style IDs (outcomes=0ML...) are rejected by DraftKings, so those open the
      game page instead, where the bet is one tap away. New-style IDs (0QA...) work as bet slips."""
    if not url:
        return url
    if "pointsbet.com" in url:   # OddsPapi's Fanatics links still point at PointsBet's old Australian site
        return "https://sportsbook.fanatics.com/"
    if "draftkings.com/event/" in url and "outcomes=0ML" in url:
        return url.split("?", 1)[0]
    if "sportsbook.fanduel.com/addToBetslip" in url:
        # FanDuel bet-slip IDs from the feed say "selection not added" in MA, in either format
        return "https://sportsbook.fanduel.com/"
    return url.replace("#", "%23")


def pick_link(book: str, q: "Quote", cfg: Dict) -> Optional[str]:
    """Bet-slip link, or the game page for books whose bet-slip IDs don't work in the user's state
    (config "event_link_books"; FanDuel's IDs say "selection not added" in MA)."""
    if book in (cfg.get("event_link_books") or []):
        ev = q.link or ""
        if ev.startswith("/") and book == "fanduel":
            ev = "https://sportsbook.fanduel.com" + ev
        if ev.startswith("http"):
            return ev
        return EVENT_HOME.get(book) or q.betslip
    return q.betslip or q.link


EVENT_HOME = {"fanduel": "https://sportsbook.fanduel.com/"}


def parse_markets(payload: Any) -> Dict[int, Dict]:
    out: Dict[int, Dict] = {}
    for m in payload if isinstance(payload, list) else []:
        try:
            mid = int(m["marketId"])
        except (KeyError, TypeError, ValueError):
            continue
        out[mid] = {
            "name": m.get("marketName") or f"Market {mid}",
            "type": m.get("marketType"), "handicap": m.get("handicap"), "period": m.get("period"),
            "player_prop": bool(m.get("playerProp")), "sport_id": m.get("sportId"),
            "outcomes": {int(o["outcomeId"]): o.get("outcomeName") for o in m.get("outcomes") or []
                         if isinstance(o, dict) and "outcomeId" in o},
        }
    return out


def _num(x) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ fees
def effective_price(book: str, quoted: float, fees: Dict[str, Dict]) -> float:
    """Apply a per-book fee model. Default: none (sportsbook odds already include the margin)."""
    rule = fees.get(book)
    if not rule:
        return quoted
    if rule.get("type") == "kalshi_taker":
        p = 1.0 / quoted               # Kalshi contract price in dollars
        return em.kalshi_effective_decimal(round(p, 2), float(rule.get("rate", 0.07)), rule.get("contracts"))
    if rule.get("type") == "commission":   # exchange commission on winnings
        c = float(rule.get("rate", 0.0))
        return 1 + (quoted - 1) * (1 - c)
    return quoted


# ------------------------------------------------------------------ core
def fair_lines(quotes: Dict[str, Dict], markets: Dict[int, Dict], sharp_books: List[str],
               method: str = "multiplicative", max_sharp_vig: float = 0.10,
               include_props: bool = False) -> Dict[Tuple[str, int, str], FairLine]:
    """De-vig each sharp book's complete market and average across sharp books."""
    collected: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
    for book in sharp_books:
        for fid, mkts in (quotes.get(book) or {}).items():
            for mid, outcomes in mkts.items():
                meta = markets.get(mid)
                if meta and meta["player_prop"] and not include_props:
                    continue
                outcome_ids = sorted(meta["outcomes"]) if meta and meta["outcomes"] else sorted(outcomes)
                if len(outcome_ids) < 2:
                    continue
                player_keys = set()
                for oid in outcome_ids:
                    player_keys |= set((outcomes.get(oid) or {}).keys())
                for pk in player_keys:
                    if pk != "0" and not include_props:
                        continue
                    qs = [(outcomes.get(oid) or {}).get(pk) for oid in outcome_ids]
                    if any(q is None or not q.active or q.price <= 1.0 for q in qs):
                        continue
                    prices = [q.price for q in qs]
                    vig = em.overround(prices)
                    if vig < -0.005 or vig > max_sharp_vig:
                        continue  # self-arbitrage or absurd margin: stale or mismatched data
                    probs = em.devig(prices, method)
                    key = (fid, mid, pk)
                    c = collected.setdefault(key, {"outcome_ids": outcome_ids, "sets": [], "books": [], "vigs": [], "limits": [], "changed": []})
                    if c["outcome_ids"] != outcome_ids:
                        continue
                    c["sets"].append(probs)
                    c["books"].append(book)
                    c["vigs"].append(vig)
                    lims = [q.max_stake for q in qs if q.max_stake is not None]
                    if lims:
                        c["limits"].append(min(lims))
                    c["changed"] += [t for t in (parse_iso(q.changed_at) for q in qs if q.changed_at) if t]
    out: Dict[Tuple[str, int, str], FairLine] = {}
    for key, c in collected.items():
        probs = em.combine_fair(c["sets"])
        out[key] = FairLine(fixture_id=key[0], market_id=key[1], player_key=key[2], outcome_ids=c["outcome_ids"],
                            probs=probs, sharp_books=c["books"], sharp_vig=sum(c["vigs"]) / len(c["vigs"]),
                            sharp_limit=max(c["limits"]) if c["limits"] else None,
                            sharp_changed=max(c["changed"]) if c["changed"] else None)
    return out


def find_flags(quotes: Dict[str, Dict], fair: Dict[Tuple[str, int, str], FairLine],
               fixtures: Dict[str, Dict], cfg: Dict[str, Any], now: Optional[datetime] = None,
               prev_fair: Optional[Dict[Tuple[str, int, int, str], float]] = None) -> List[Flag]:
    """prev_fair: fair chances from the previous scan, keyed (fixture, market, outcome, player_key),
    used to spot bets where the sharp book moved toward the bet and the book hasn't updated."""
    now = now or datetime.now(timezone.utc)
    min_edge = float(cfg.get("min_edge", 0.02))
    suspicious_edge = float(cfg.get("suspicious_edge", 0.10))
    max_dec = float(cfg.get("max_decimal_odds", 6.0))
    min_dec = float(cfg.get("min_decimal_odds", 1.2))
    hours_ahead = float(cfg.get("hours_ahead", 48))
    min_minutes = float(cfg.get("min_minutes_before_start", 5))
    min_sharp_books = int(cfg.get("min_sharp_books", 1))
    fees = cfg.get("fees", {}) or {}
    bankroll = float(cfg.get("bankroll", 1000))
    kelly_mult = float(cfg.get("kelly_multiplier", 0.25))
    max_pct = float(cfg.get("max_stake_pct", 0.02))
    lag_move = float(cfg.get("lag_min_move", 0.01))
    prev_fair = prev_fair or {}
    flags: List[Flag] = []
    for book in cfg.get("target_books", []):
        for fid, mkts in (quotes.get(book) or {}).items():
            fx = fixtures.get(fid) or {}
            start = parse_iso(fx.get("true_start_time") or fx.get("start_time"))
            if start is None:
                continue
            if start < now + timedelta(minutes=min_minutes) or start > now + timedelta(hours=hours_ahead):
                continue
            if not on_today(start, now, cfg):
                continue
            for mid, outcomes in mkts.items():
                for oid, by_player in outcomes.items():
                    for pk, q in by_player.items():
                        fl = fair.get((fid, mid, pk))
                        if fl is None or oid not in fl.outcome_ids or len(fl.sharp_books) < min_sharp_books:
                            continue
                        if not q.active or not (min_dec <= q.price <= max_dec):
                            continue
                        p = fl.probs[fl.outcome_ids.index(oid)]
                        eff = effective_price(book, q.price, fees)
                        edge = em.ev_per_dollar(p, eff)
                        if edge < min_edge:
                            continue
                        reasons = []
                        stale_h = None
                        ch = parse_iso(q.changed_at) if q.changed_at else None
                        if ch is not None:
                            stale_h = (now - ch).total_seconds() / 3600
                        stale = stale_h is not None and stale_h > float(cfg.get("stale_hours", 6))
                        if stale:
                            reasons.append(f"{book}'s price hasn't changed in {stale_h:.0f} hours: it may have been pulled")
                        age_min = None if ch is None else max(0.0, (now - ch).total_seconds() / 60)
                        sharp_moved_since = (ch is not None and fl.sharp_changed is not None
                                             and fl.sharp_changed > ch + timedelta(minutes=10))
                        gone_note = ""
                        if (not stale and sharp_moved_since and age_min is not None
                                and age_min > float(cfg.get("stale_minutes", 60))):
                            since = f"{age_min / 60:.1f} hours" if age_min >= 90 else f"{age_min:.0f} minutes"
                            gone_note = (f"{book}'s price hasn't changed in {since}, but {fl.sharp_books[0]} has moved "
                                         f"since: the price may already be gone, or the odds feed is behind")
                            reasons.append(gone_note)
                        lag_note = ""
                        prev = prev_fair.get((fid, mid, oid, pk))
                        if (not stale and not gone_note and prev is not None and p - prev >= lag_move
                                and sharp_moved_since):
                            mins = (now - ch).total_seconds() / 60
                            since = f"{mins / 60:.0f} hours" if mins >= 90 else f"{mins:.0f} minutes"
                            lag_note = (f"{fl.sharp_books[0]} moved toward this bet ({prev:.0%} to {p:.0%} since the "
                                        f"last scan), but {book} hasn't changed its price in {since}")
                        if edge > suspicious_edge:
                            reasons.append(f"edge above {suspicious_edge:.0%}: check the line matches before betting")
                        if fl.sharp_limit is not None and fl.sharp_limit < float(cfg.get("low_sharp_limit", 500)):
                            reasons.append("sharp book's limit is low, so its price is less reliable")
                        flags.append(Flag(
                            fixture_id=fid, market_id=mid, outcome_id=oid, player_key=pk, book=book,
                            price=eff, quoted_price=q.price, fair_p=p, edge=edge,
                            stake=em.suggested_stake(p, eff, bankroll, kelly_mult, max_pct,
                                                     round_to=float(cfg.get("stake_round", 1.0))),
                            sharp_books=fl.sharp_books, sharp_vig=fl.sharp_vig, sharp_limit=fl.sharp_limit,
                            suspicious=edge > suspicious_edge or stale or bool(gone_note), reasons=reasons,
                            link=pick_link(book, q, cfg), lag_note=lag_note, price_age_min=age_min,
                            worst_price=(worst_ok_price(p, float(cfg.get("worst_price_edge", 0.01)))
                                         if not fees.get(book) else None),
                            gone_note=gone_note))
    flags.sort(key=lambda f: f.edge, reverse=True)
    return flags


# ------------------------------------------------------------------ closing line
def closing_fair(history: Any, market_id: int, outcome_ids: List[int], player_key: str,
                 sharp_books: List[str], start: datetime, method: str = "multiplicative",
                 max_sharp_vig: float = 0.10) -> Tuple[Optional[List[float]], str]:
    """Fair probabilities from each sharp book's last active prices before `start`."""
    books = (history or {}).get("bookmakers") or {}
    sets, used = [], []
    for book in sharp_books:
        m = (((books.get(book) or {}).get("markets") or {}).get(str(market_id)) or {})
        outs = m.get("outcomes") or {}
        prices = []
        for oid in outcome_ids:
            entries = (((outs.get(str(oid)) or {}).get("players") or {}).get(player_key)) or []
            last = None
            last_t = None
            for e in entries if isinstance(entries, list) else []:
                t = parse_iso(e.get("createdAt"))
                if t is None or t > start or not e.get("active", True):
                    continue  # suspended entries carry no price signal
                if last_t is None or t > last_t:
                    last_t, last = t, e
            if last is None or not last.get("price") or float(last["price"]) <= 1:
                prices = None
                break
            prices.append(float(last["price"]))
        if not prices:
            continue
        vig = em.overround(prices)
        if vig < -0.005 or vig > max_sharp_vig:
            continue
        sets.append(em.devig(prices, method))
        used.append(book)
    if not sets:
        return None, "no complete sharp closing market"
    return em.combine_fair(sets), "close from " + ",".join(used)


# ------------------------------------------------------------------ arbitrage
@dataclass
class Arb:
    fixture_id: str
    market_id: int
    player_key: str
    legs: List[Tuple[int, str, float, float]]   # (outcome_id, book, effective price, quoted price)
    profit: float                                  # guaranteed return per $1 staked in total
    stakes: List[float]                            # share of the total stake on each leg
    warnings: List[str] = field(default_factory=list)


def find_arbs(quotes: Dict[str, Dict], markets: Dict[int, Dict], fixtures: Dict[str, Dict],
              cfg: Dict[str, Any], now: Optional[datetime] = None) -> List[Arb]:
    """Markets where the best price on every outcome, taken across the books you can bet at,
    adds up to less than 100% implied probability."""
    now = now or datetime.now(timezone.utc)
    books = cfg.get("target_books", [])
    fees = cfg.get("fees", {}) or {}
    min_profit = float(cfg.get("min_arb_profit", 0.0))
    sus = float(cfg.get("suspicious_arb", 0.05))
    hours_ahead = float(cfg.get("arb_hours_ahead", 168))
    min_minutes = float(cfg.get("min_minutes_before_start", 5))
    best: Dict[Tuple[str, int, str], Dict[int, Tuple[float, str, float]]] = {}
    for book in books:
        for fid, mkts in (quotes.get(book) or {}).items():
            for mid, outs in mkts.items():
                for oid, players in outs.items():
                    for pk, q in players.items():
                        if not q.active or q.price <= 1:
                            continue
                        eff = effective_price(book, q.price, fees)
                        cur = best.setdefault((fid, mid, pk), {}).get(oid)
                        if cur is None or eff > cur[0]:
                            best[(fid, mid, pk)][oid] = (eff, book, q.price)
    out: List[Arb] = []
    for (fid, mid, pk), legs in best.items():
        meta = markets.get(mid)
        if not meta or len(meta["outcomes"]) < 2 or (meta["player_prop"] and not cfg.get("include_player_props")):
            continue
        fx = fixtures.get(fid) or {}
        start = parse_iso(fx.get("true_start_time") or fx.get("start_time"))
        if start is None or start < now + timedelta(minutes=min_minutes) or start > now + timedelta(hours=hours_ahead):
            continue
        if not on_today(start, now, cfg):
            continue
        oids = sorted(meta["outcomes"])
        if any(o not in legs for o in oids):
            continue
        inv = [1.0 / legs[o][0] for o in oids]
        s = sum(inv)
        profit = 1.0 / s - 1.0
        if profit <= min_profit:
            continue
        if len({legs[o][1] for o in oids}) == 1:
            continue   # every leg at one book: a data glitch, never a real arb
        warnings = []
        if pk != "0":
            warnings.append("player prop: check both books void the bet the same way if the player doesn't play")
        if profit > sus:
            warnings.append(f"profit above {sus:.0%}: usually a stale price or mismatched market")
        name = str(meta.get("name") or "")
        if len(oids) == 2 and meta.get("type") == "moneyline" and str(meta.get("period")) not in ("result", "fulltime"):
            warnings.append("part-game winner can end tied: check both books settle a tie the same way")
        if len(oids) == 2 and meta.get("type") == "moneyline" and "overtime" not in name.lower() and fx.get("sport_id") in (10,):
            warnings.append("check whether a draw is possible")
        out.append(Arb(fid, mid, pk, [(o, legs[o][1], legs[o][0], legs[o][2]) for o in oids], profit,
                       [x / s for x in inv], warnings))
    out.sort(key=lambda a: -a.profit)
    return out


def arb_rows(arbs: List[Arb], markets: Dict[int, Dict], fixtures: Dict[str, Dict], ts: float) -> List[Dict[str, Any]]:
    rows = []
    for a in arbs:
        meta = markets.get(a.market_id) or {}
        fx = fixtures.get(a.fixture_id) or {}
        rows.append({
            "ts": ts, "fixture_id": a.fixture_id, "market_id": a.market_id, "market_name": meta.get("name"),
            "market_type": meta.get("type"), "handicap": meta.get("handicap"), "period": meta.get("period"),
            "p1_name": fx.get("p1_name"), "p2_name": fx.get("p2_name"), "league": fx.get("league"),
            "start": fx.get("true_start_time") or fx.get("start_time"), "profit": a.profit, "warnings": a.warnings,
            "legs": [{"outcome_name": (meta.get("outcomes") or {}).get(o, str(o)), "book": b, "price": p, "quoted": qp,
                      "share": sh} for (o, b, p, qp), sh in zip(a.legs, a.stakes)],
        })
    return rows


def apply_second_opinion(flags: List["Flag"], second: Dict[Tuple[str, int, str], "FairLine"], book: str,
                         min_edge: float = 0.0, dispute_below: float = -0.01) -> None:
    """Check each flagged bet against a second sharp book's no-vig price (not averaged in).
    "confirmed" if it's still +EV there, "disputed" only if it's clearly -EV there (below
    dispute_below), "neutral" in between. Bets the second book doesn't price are left alone."""
    for f in flags:
        fl = second.get((f.fixture_id, f.market_id, str(f.player_key)))
        if fl is None or f.outcome_id not in fl.outcome_ids:
            continue
        pc = fl.probs[fl.outcome_ids.index(f.outcome_id)]
        ec = pc * f.price - 1
        fair_am = em.decimal_to_american(1 / pc) if pc > 0 else None
        if ec > min_edge:
            f.confirm = "confirmed"
            f.confirm_note = f"{book} agrees: fair {fair_am:+.0f}, edge {ec:+.1%} there too"
        elif ec < dispute_below:
            f.confirm = "disputed"
            f.confirm_note = f"{book} disagrees: its fair price is {fair_am:+.0f}, so the edge is {ec:+.1%} by its numbers"
        else:
            f.confirm = "neutral"
            f.confirm_note = f"{book} is about even on it: fair {fair_am:+.0f}, edge {ec:+.1%} there"
