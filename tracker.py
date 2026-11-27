"""Bet tracker: the bets you actually placed, their results, profit and closing line value.

A bet is logged against a board ID (a flag), so its closing line comes from the scanner's
own grading: CLV = the price you got x the sharp closing fair probability - 1.
Bonus bets are tracked apart from cash: a losing bonus bet costs no cash, and a winning
one pays only the profit.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import ev_math as em
from labels import bet_label, game_label

SCHEMA = """
CREATE TABLE IF NOT EXISTS bets (
  bet_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, flag_id INTEGER, fixture_id TEXT,
  book TEXT, label TEXT, game TEXT, start TEXT, price REAL, stake REAL, is_bonus INTEGER,
  fair_p REAL, result TEXT, settled_ts REAL, note TEXT
);
"""
RESULTS = {"w": "win", "win": "win", "l": "loss", "loss": "loss", "lose": "loss", "p": "push", "push": "push",
           "v": "void", "void": "void"}


def ensure(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


def parse_price(s: str) -> Optional[float]:
    """'+120', '-110' (American) or '2.2' (decimal) -> decimal odds."""
    s = str(s).strip().replace(" ", "")
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if s[0] in "+-" or abs(v) >= 100:
        try:
            return em.american_to_decimal(v)
        except ValueError:
            return None
    return v if v > 1 else None


def flag_row(store, flag_id: int) -> Optional[Dict[str, Any]]:
    r = store.db.execute("""SELECT fl.*, fx.p1_name, fx.p2_name, fx.p1_id, fx.p2_id, fx.league,
                            COALESCE(fx.true_start_time, fx.start_time) AS start
                            FROM flags fl JOIN fixtures fx USING(fixture_id) WHERE fl.flag_id=?""", (flag_id,)).fetchone()
    return dict(r) if r else None


def add_bet(store, flag_id: int, stake: float, price: Optional[float] = None, is_bonus: bool = False,
            note: str = "") -> int:
    ensure(store)
    f = flag_row(store, flag_id)
    if f is None:
        raise ValueError(f"no board ID {flag_id}")
    if stake <= 0:
        raise ValueError("stake must be above zero")
    price = price or f["last_price"]
    cur = store.db.execute("""INSERT INTO bets(ts, flag_id, fixture_id, book, label, game, start, price, stake,
                              is_bonus, fair_p, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (time.time(), flag_id, f["fixture_id"], f["book"], bet_label(f), game_label(f), f["start"],
                            price, stake, int(bool(is_bonus)), f["last_fair_p"], note))
    store.db.commit()
    return cur.lastrowid


def settle(store, bet_id: int, result: str) -> None:
    ensure(store)
    res = RESULTS.get(result.strip().lower())
    if res is None:
        raise ValueError("result must be win, loss, push or void")
    n = store.db.execute("UPDATE bets SET result=?, settled_ts=? WHERE bet_id=?", (res, time.time(), bet_id)).rowcount
    store.db.commit()
    if not n:
        raise ValueError(f"no bet {bet_id}")


def remove(store, bet_id: int) -> bool:
    ensure(store)
    n = store.db.execute("DELETE FROM bets WHERE bet_id=?", (bet_id,)).rowcount
    store.db.commit()
    return bool(n)


def profit(b: Dict[str, Any]) -> Optional[float]:
    """Cash profit of a settled bet. Bonus bets: win pays profit only, loss costs nothing."""
    r = b.get("result")
    if r is None:
        return None
    if r == "win":
        return b["stake"] * (b["price"] - 1)
    if r == "loss":
        return 0.0 if b["is_bonus"] else -b["stake"]
    return 0.0


def expected(b: Dict[str, Any]) -> float:
    """Expected cash profit when placed, using the fair probability at the time."""
    p = b["fair_p"]
    if b["is_bonus"]:
        return b["stake"] * p * (b["price"] - 1)
    return b["stake"] * (p * b["price"] - 1)


def all_bets(store) -> List[Dict[str, Any]]:
    ensure(store)
    rows = [dict(r) for r in store.db.execute("""SELECT b.*, fl.close_fair_p FROM bets b
                                                 LEFT JOIN flags fl USING(flag_id) ORDER BY b.ts DESC""")]
    for b in rows:
        b["profit"] = profit(b)
        b["expected"] = expected(b)
        b["clv"] = (b["price"] * b["close_fair_p"] - 1) if b.get("close_fair_p") else None
    return rows


def summary(store) -> Dict[str, Any]:
    bets = all_bets(store)
    cash = [b for b in bets if not b["is_bonus"]]
    bonus = [b for b in bets if b["is_bonus"]]
    settled_cash = [b for b in cash if b["profit"] is not None and b["result"] != "void"]
    staked = sum(b["stake"] for b in settled_cash)
    pnl = sum(b["profit"] for b in settled_cash)
    clvs = [b["clv"] for b in bets if b["clv"] is not None and not b["is_bonus"]]
    bonus_settled = [b for b in bonus if b["profit"] is not None and b["result"] != "void"]
    return {
        "bets": bets[:200],
        "n": len(bets), "open": sum(1 for b in bets if b["result"] is None),
        "cash_n": len(settled_cash), "staked": staked, "profit": pnl,
        "roi": (pnl / staked) if staked else None,
        "expected": sum(b["expected"] for b in settled_cash),
        "clv": (sum(clvs) / len(clvs)) if clvs else None, "clv_n": len(clvs),
        "wins": sum(1 for b in settled_cash if b["result"] == "win"),
        "bonus_n": len(bonus_settled),
        "bonus_used": sum(b["stake"] for b in bonus_settled),
        "bonus_cash": sum(b["profit"] for b in bonus_settled),
    }


# ---------------------------------------------------------------- interactive menu
def _ask(prompt: str, default: str = "") -> str:
    try:
        s = input(prompt).strip()
    except EOFError:
        return default
    return s or default


def _money(x: Optional[float]) -> str:
    if x is None:
        return "-"
    return ("-$" if x < 0 else "$") + f"{abs(x):,.2f}"


def board_choices(store, limit: int = 15) -> List[Dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    rows = [dict(r) for r in store.db.execute("""SELECT fl.*, fx.p1_name, fx.p2_name, fx.league,
               COALESCE(fx.true_start_time, fx.start_time) AS start FROM flags fl JOIN fixtures fx USING(fixture_id)
               WHERE fl.live=1 AND COALESCE(fx.true_start_time, fx.start_time) > ? ORDER BY fl.last_edge DESC""",
                                            (now_iso,))]
    import report
    best, extra = {}, {}
    for r in rows:                       # sorted by edge: first per side is the board's main pick
        k = report.side_key(r)
        if k in best:
            extra.setdefault(k, []).append(r["flag_id"])
        else:
            best[k] = r
    out = list(best.values())[:limit]
    for r in out:
        r["other_ids"] = extra.get(report.side_key(r), [])
    return out


def menu(store, out=print) -> None:
    ensure(store)
    while True:
        out("\nBet tracker\n  1  Log a bet you placed\n  2  Settle bets (enter results)\n"
            "  3  Show my results\n  4  Remove a bet logged by mistake\n  Q  Quit")
        c = _ask("Choose: ", "q").lower()
        if c in ("q", "quit", "exit"):
            return
        try:
            if c == "1":
                choices = board_choices(store)
                if choices:
                    out("\nOn the board now (ID, edge, bet):")
                    for r in choices:
                        out(f"  {r['flag_id']:>5}  {r['last_edge']:+.1%}  {r['book']:<10} "
                            f"{em.fmt_american(r['last_price']):>5}  {bet_label(r)}  ({game_label(r)})"
                        + (f"  [other books/lines: IDs {', '.join(map(str, r['other_ids']))}]" if r["other_ids"] else ""))
                fid = int(_ask("\nBoard ID of the bet: "))
                f = flag_row(store, fid)
                if f is None:
                    out("No bet with that ID."); continue
                out(f"  {bet_label(f)} at {f['book']} ({game_label(f)})")
                stake = float(_ask("Stake in dollars: ").replace("$", ""))
                p = _ask(f"Price you got (Enter for {em.fmt_american(f['last_price'])}): ")
                price = parse_price(p) if p else f["last_price"]
                if price is None:
                    out("Couldn't read that price."); continue
                bonus = _ask("Was it a bonus bet? (y/N): ", "n").lower().startswith("y")
                bid = add_bet(store, fid, stake, price, bonus)
                b = [x for x in all_bets(store) if x["bet_id"] == bid][0]
                out(f"Logged bet #{bid}: {_money(stake)}{' bonus' if bonus else ''} at {em.fmt_american(price)}. "
                    f"Expected profit {_money(b['expected'])}.")
            elif c == "2":
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                open_b = [b for b in all_bets(store) if b["result"] is None]
                started = [b for b in open_b if str(b["start"] or "") < now_iso]
                if not open_b:
                    out("No open bets."); continue
                if not started:
                    out(f"{len(open_b)} open bet(s), but none of their games have started yet."); continue
                for b in started:
                    r = _ask(f"#{b['bet_id']} {b['label']} at {b['book']} {em.fmt_american(b['price'])} "
                             f"({b['game']}): won, lost, push, or Enter to skip [w/l/p]: ").lower()
                    if r:
                        settle(store, b["bet_id"], r)
                out("Saved.")
            elif c == "3":
                s = summary(store)
                out(f"\nBets logged: {s['n']} ({s['open']} open)")
                if s["cash_n"]:
                    out(f"Cash bets settled: {s['cash_n']}, won {s['wins']}. Staked {_money(s['staked'])}, "
                        f"profit {_money(s['profit'])} (ROI {s['roi']:+.1%}). Expected profit was {_money(s['expected'])}.")
                if s["clv_n"]:
                    out(f"Average closing line value on your cash bets: {s['clv']:+.2%} over {s['clv_n']} bets.")
                if s["bonus_n"]:
                    out(f"Bonus bets: {_money(s['bonus_used'])} used, turned into {_money(s['bonus_cash'])} cash.")
                out("Results and CLV are also on the board's Results tab.")
            elif c == "4":
                for b in all_bets(store)[:15]:
                    out(f"  #{b['bet_id']}  {b['label']} at {b['book']}  {_money(b['stake'])}  {b['result'] or 'open'}")
                bid = int(_ask("Bet number to remove: "))
                out("Removed." if remove(store, bid) else "No bet with that number.")
        except ValueError as e:
            out(f"Couldn't do that: {e}")
