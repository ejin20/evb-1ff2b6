"""Free phone alerts through ntfy (https://ntfy.sh): install the ntfy app, subscribe to your topic.

Anyone who knows a topic name can read it, so the topic is a long random string. Alerts carry
only bet details (teams, book, price, edge), never your API key or account information.
"""
from __future__ import annotations

import secrets
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional

import ev_math as em
import engine
from labels import bet_label, game_label

DEFAULT_SERVER = "https://ntfy.sh"


def new_topic() -> str:
    return "evscan-" + secrets.token_hex(8)


def _header(s: str) -> str:
    # HTTP headers must be plain ASCII
    return s.encode("ascii", "replace").decode("ascii").replace("?", "-")


def send(topic: str, title: str, body: str, click: Optional[str] = None, priority: int = 3,
         tags: str = "moneybag", server: str = DEFAULT_SERVER, timeout: float = 10.0) -> Optional[str]:
    """Send one notification. Returns None on success, or an error message."""
    if not topic:
        return "no ntfy_topic set"
    headers = {"Title": _header(title), "Priority": str(priority), "Tags": tags}
    if click and click.startswith("http"):
        headers["Click"] = click
    req = urllib.request.Request(f"{server.rstrip('/')}/{topic}", data=body.encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return None
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except (urllib.error.URLError, OSError) as e:
        return str(getattr(e, "reason", e))


def local_time(iso: Optional[str]) -> str:
    d = engine.parse_iso(iso)
    if d is None:
        return ""
    d = d.astimezone()
    return d.strftime("%a ") + d.strftime("%I:%M %p").lstrip("0")


def format_alert(r: Dict[str, Any]) -> Dict[str, str]:
    """r: a flags row joined with its fixture (needs last_edge, last_price, last_fair_p, stake, flag_id...)."""
    label = bet_label(r)
    title = ("SUPER HIGH CONFIDENCE: " if r.get("tier") == "super" else "") + ("Line move! " if r.get("lag_note") else "") \
        + ("2 sharps agree: " if r.get("confirm") == "confirmed" and r.get("tier") != "super" else "") \
        + f"{r['last_edge']:+.1%} {r['book']}: {label}"
    body = (f"{label} at {r['book']} {em.fmt_american(r['last_price'])} "
            f"(fair {em.fmt_american(1 / r['last_fair_p'])})"
            + (f", still +EV down to {em.fmt_american(r['worst_price'])}"
               if r.get("worst_price") and r["worst_price"] < r["last_price"] else "") + "\n"
            f"{game_label(r)} · {local_time(r.get('start'))}\n"
            f"Suggested stake ${(r.get('stake') or 0):g} · board ID {r['flag_id']}"
            + (f"\n{r['lag_note']}. Bet soon: {r['book']} usually catches up." if r.get("lag_note") else "")
            + (f"\nConfirmed by 2 sharp books: {r['confirm_note']}." if r.get("confirm") == "confirmed" else ""))
    return {"title": title, "body": body, "click": engine.fix_link(r.get("betslip")) or ""}


def notify_new_bets(cfg: Dict[str, Any], rows: List[Dict[str, Any]], max_each: int = 6) -> List[str]:
    """Send one alert per new bet (best first), then a summary if there are more. Returns errors."""
    topic, server = cfg.get("ntfy_topic") or "", cfg.get("ntfy_server") or DEFAULT_SERVER
    if not topic or not rows:
        return []
    errors = []
    for r in rows[:max_each]:
        a = format_alert(r)
        err = send(topic, a["title"], a["body"], a["click"], priority=5 if r.get("tier") == "super" else 4 if r["last_edge"] >= 0.04 or r.get("lag_note") else 3,
                   tags="star,moneybag" if r.get("tier") == "super" else "moneybag",
                   server=server)
        if err:
            errors.append(err)
            break
    if len(rows) > max_each and not errors:
        err = send(topic, f"{len(rows) - max_each} more +EV bets", "Open the EV Board to see them all.",
                   click=cfg.get("board_url") or None, server=server, tags="clipboard")
        if err:
            errors.append(err)
    return errors
