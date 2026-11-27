"""Odds math for the +EV scanner. Pure functions, no I/O.

Conventions
- Prices are decimal odds (2.10 means a $1 stake returns $2.10 including the stake).
- Probabilities are floats in (0, 1).
- EV and edge are per $1 staked: 0.03 means +3 cents per dollar on average.
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional, Sequence


# ---------------------------------------------------------------- conversions
def american_to_decimal(american: float) -> float:
    a = float(american)
    if a == 0 or -100 < a < 100:
        raise ValueError(f"not a valid American price: {american}")
    return 1 + (a / 100 if a > 0 else 100 / -a)


def decimal_to_american(dec: float) -> int:
    if dec <= 1:
        raise ValueError(f"decimal odds must be > 1, got {dec}")
    if dec >= 2:
        return int(round((dec - 1) * 100))
    return int(round(-100 / (dec - 1)))


def fmt_american(dec: Optional[float]) -> str:
    if dec is None or dec <= 1:
        return "-"
    a = decimal_to_american(dec)
    return f"+{a}" if a > 0 else str(a)


def implied(dec: float) -> float:
    return 1.0 / dec


def overround(prices: Sequence[float]) -> float:
    """Sum of implied probabilities minus 1 (the book's margin, 0.048 = 4.8%)."""
    return sum(1.0 / p for p in prices) - 1.0


# ---------------------------------------------------------------- de-vig
def devig_multiplicative(prices: Sequence[float]) -> List[float]:
    """Scale implied probabilities so they sum to 1 (the standard method)."""
    imp = [1.0 / p for p in prices]
    s = sum(imp)
    return [x / s for x in imp]


def devig_power(prices: Sequence[float], tol: float = 1e-12) -> List[float]:
    """Find k with sum(implied_i ** k) == 1. Puts more of the margin on longshots,
    which usually fits real books better when one side is a big favourite."""
    imp = [1.0 / p for p in prices]
    if abs(sum(imp) - 1) < tol:
        return list(imp)
    lo, hi = 0.01, 100.0
    for _ in range(200):
        k = (lo + hi) / 2
        s = sum(x ** k for x in imp)
        if s > 1:
            lo = k  # need bigger k to shrink the sum (x < 1)
        else:
            hi = k
        if hi - lo < tol:
            break
    k = (lo + hi) / 2
    probs = [x ** k for x in imp]
    s = sum(probs)
    return [p / s for p in probs]


DEVIG = {"multiplicative": devig_multiplicative, "power": devig_power}


def devig(prices: Sequence[float], method: str = "multiplicative") -> List[float]:
    if len(prices) < 2:
        raise ValueError("need at least two outcomes to remove the vig")
    if any(p is None or p <= 1 for p in prices):
        raise ValueError(f"invalid prices {prices}")
    return DEVIG[method](prices)


# ---------------------------------------------------------------- EV and sizing
def ev_per_dollar(fair_p: float, dec: float) -> float:
    """Expected profit per $1 staked at decimal price `dec` if the true chance is fair_p."""
    return fair_p * dec - 1.0


def kelly_fraction(fair_p: float, dec: float) -> float:
    """Full-Kelly fraction of bankroll. 0 when there is no edge."""
    b = dec - 1.0
    if b <= 0:
        return 0.0
    f = (fair_p * dec - 1.0) / b
    return max(0.0, f)


def suggested_stake(fair_p: float, dec: float, bankroll: float,
                    kelly_mult: float = 0.25, max_pct: float = 0.02,
                    round_to: float = 1.0) -> float:
    """Fractional Kelly, capped at max_pct of bankroll, rounded down to round_to."""
    f = kelly_fraction(fair_p, dec) * kelly_mult
    f = min(f, max_pct)
    stake = bankroll * f
    if round_to > 0:
        stake = math.floor(stake / round_to) * round_to
    return max(0.0, stake)


def kalshi_effective_decimal(price_dollars: float, rate: float = 0.07,
                             contracts: Optional[int] = None) -> float:
    """Decimal odds for buying Kalshi contracts at `price_dollars` after the taker fee.
    Fee assumed rate * C * p * (1 - p) for an order of C contracts, rounded up to the cent
    (check the series' fee_type/fee_multiplier). With contracts=None the rounding is ignored,
    which is right for orders of more than a few dozen contracts."""
    per = rate * price_dollars * (1 - price_dollars)
    if contracts:
        per = math.ceil(per * contracts * 100 - 1e-9) / 100 / contracts
    return 1.0 / (price_dollars + per)


# ---------------------------------------------------------------- consensus
def combine_fair(prob_sets: Iterable[Sequence[float]]) -> Optional[List[float]]:
    """Average several books' de-vigged probabilities outcome by outcome."""
    sets = [list(s) for s in prob_sets if s]
    if not sets:
        return None
    n = len(sets[0])
    if any(len(s) != n for s in sets):
        raise ValueError("probability sets have different lengths")
    avg = [sum(s[i] for s in sets) / len(sets) for i in range(n)]
    tot = sum(avg)
    return [a / tot for a in avg]


# ---------------------------------------------------------------- statistics
def mean_ci(xs: Sequence[float], z: float = 1.96) -> Dict[str, float]:
    """Mean with a normal-approximation 95% interval. Fine for n >= ~30."""
    n = len(xs)
    if n == 0:
        return {"n": 0, "mean": float("nan"), "lo": float("nan"), "hi": float("nan"), "se": float("nan")}
    m = sum(xs) / n
    if n == 1:
        return {"n": 1, "mean": m, "lo": float("nan"), "hi": float("nan"), "se": float("nan")}
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    se = math.sqrt(var / n)
    return {"n": n, "mean": m, "lo": m - z * se, "hi": m + z * se, "se": se}
