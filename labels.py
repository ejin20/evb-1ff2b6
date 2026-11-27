"""Plain-English bet labels, shared by the console, alerts and the bet tracker.
Mirrors betLabel() in the board's JavaScript."""
from __future__ import annotations

from typing import Any, Dict


def _team(r: Dict[str, Any], o: str) -> str:
    if o == "1":
        return r.get("p1_name") or "Team 1"
    if o == "2":
        return r.get("p2_name") or "Team 2"
    if o.upper() == "X":
        return "Draw"
    return o


def _num(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return ""
    return f"{v:g}"


STATS = {"points": "points", "rebounds": "rebounds", "assists": "assists", "threes": "threes",
         "ptsass": "pts + ast", "ptsreb": "pts + reb", "rebass": "reb + ast", "ptsrebass": "pts + reb + ast",
         "passyards": "passing yards", "rushyards": "rushing yards", "receivingyards": "receiving yards",
         "rushrec": "rush + rec yards", "receptions": "receptions", "passattempts": "pass attempts",
         "passcompletions": "completions", "rushattempts": "rush attempts", "passtds": "passing TDs",
         "interceptions": "interceptions", "tacass": "tackles + assists", "kickingpoints": "kicking points",
         "longestpasscomp": "longest completion", "longestrushyards": "longest rush",
         "longestreception": "longest reception", "kills": "kills", "headshots": "headshots"}


def is_prop(r: Dict[str, Any]) -> bool:
    return str(r.get("player_key") or "0") != "0"


def stat_name(market_type: str) -> str:
    suffix = str(market_type or "").split("-", 1)[-1]
    return STATS.get(suffix, suffix.replace("_", " "))


def bet_label(r: Dict[str, Any]) -> str:
    mt = str(r.get("market_type") or "")
    o = str(r.get("outcome_name") or "")
    h = _num(r.get("handicap"))
    if is_prop(r):
        s = f"{r.get('player_name') or 'Player'} {o} {h} {stat_name(mt)}".strip()
        if str(r.get("period") or "result") not in ("result", "fulltime"):
            s += f" ({r.get('market_name')})"
        return s
    if mt.startswith("teamtotals"):
        tm = r.get("p1_name") if mt.endswith("team1") else r.get("p2_name")
        s = f"{tm or 'Team'} {o} {h}"
    elif mt == "totals":
        s = f"Game total {o} {h}"
    elif mt == "spreads":
        try:
            v = float(r.get("handicap"))
            v = -v if o == "2" else v
            s = f"{_team(r, o)} {v:+g}"
        except (TypeError, ValueError):
            s = _team(r, o)
    elif mt == "moneyline":
        s = f"{_team(r, o)} to win"
    else:
        s = _team(r, o) + (f" {h}" if h and h != "0" else "")
    if r.get("player_name"):
        s = f"{r['player_name']} {s}"
    if str(r.get("period") or "result") not in ("result", "fulltime"):
        s += f" ({r.get('market_name')})"
    return s


def game_label(r: Dict[str, Any]) -> str:
    return f"{r.get('p1_name') or r.get('p1_id') or '?'} vs {r.get('p2_name') or r.get('p2_id') or '?'}"
