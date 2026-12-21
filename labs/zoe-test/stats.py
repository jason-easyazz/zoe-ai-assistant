"""The statistics of Zoe's test, in one small pure module (stdlib only, no I/O).

Every number the scorecard prints comes from here, so an outside agent can re-derive it by hand. Formulas follow
docs/research/zoe-evolution-2026-12-21.md section 8.4 (as corrected by the challenge response):

* Wilson 95% interval for a pass rate.
* The exact one-sided bound on a failure rate after zero failures in n ("rule of three": 1 - alpha**(1/n)).
* The exact sign test (McNemar on discordant pairs) for a paired comparison of two versions on the same cases.
* A paired non-inferiority check against a margin declared BEFORE the run (normal approximation).
* Medians and a nearest-rank percentile for latency.

All assume independent, exchangeable cases; a hand-built case set is not a random sample of household life, so an
interval describes the case set, not the house. The scorecard says so beside every number.
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence

Z95 = 1.959963984540054          # two-sided 95%
Z95_ONE_SIDED = 1.6448536269514722  # one-sided 95%


def wilson(passed: int, n: int, z: float = Z95) -> tuple[float, float] | None:
    """Wilson score interval for ``passed`` of ``n``. None when n == 0 (no evidence is not an interval)."""
    if n <= 0:
        return None
    if not 0 <= passed <= n:
        raise ValueError(f"passed={passed} outside 0..{n}")
    p = passed / n
    z2 = z * z
    centre = p + z2 / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    den = 1 + z2 / n
    return max(0.0, (centre - half) / den), min(1.0, (centre + half) / den)


def zero_failure_bound(n: int, alpha: float = 0.05) -> float | None:
    """Exact one-sided upper bound on the true failure rate after 0 failures in ``n`` independent trials."""
    if n <= 0:
        return None
    return 1.0 - alpha ** (1.0 / n)


def binom_tail_ge(k: int, n: int, p: float = 0.5) -> float:
    """P(X >= k) for X ~ Binomial(n, p), exact."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    return math.fsum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))


def sign_test(wins: int, losses: int) -> dict:
    """Exact sign test on discordant cases: ``wins`` = cases the candidate passes and the control fails, ``losses`` the
    reverse. Under "no difference" wins ~ Binomial(wins + losses, 1/2)."""
    if wins < 0 or losses < 0:
        raise ValueError("counts must be >= 0")
    d = wins + losses
    one = binom_tail_ge(wins, d) if d else 1.0
    lo = math.fsum(math.comb(d, i) for i in range(0, min(wins, losses) + 1)) / 2 ** d if d else 1.0
    return {"discordant": d, "wins": wins, "losses": losses,
            "p_one_sided": one, "p_two_sided": min(1.0, 2 * lo)}


def min_wins(discordant: int, alpha: float = 0.05) -> int | None:
    """Fewest wins out of ``discordant`` that the exact one-sided sign test calls better at ``alpha``; None if none can."""
    for w in range(0, discordant + 1):
        if binom_tail_ge(w, discordant) < alpha:
            return w
    return None


def paired_counts(control: dict[str, bool], candidate: dict[str, bool]) -> dict:
    """Pair two runs by case id (only ids in both count). Returns n, wins, losses and both pass counts."""
    ids = sorted(set(control) & set(candidate))
    wins = sum(1 for i in ids if candidate[i] and not control[i])
    losses = sum(1 for i in ids if control[i] and not candidate[i])
    return {"n": len(ids), "wins": wins, "losses": losses,
            "control_passed": sum(1 for i in ids if control[i]),
            "candidate_passed": sum(1 for i in ids if candidate[i])}


def non_inferiority(n: int, wins: int, losses: int, margin: float, z: float = Z95_ONE_SIDED) -> dict:
    """Paired non-inferiority, normal approximation: the one-sided 95% lower bound of (candidate - control) must be above
    ``-margin``. The margin must be declared before the run; "not shown" is never "worse", it is "cannot say"."""
    if n <= 0:
        return {"n": 0, "diff": None, "lower": None, "margin": margin, "non_inferior": None}
    diff = (wins - losses) / n
    var = max(0.0, (wins + losses) / n - diff * diff)
    lower = diff - z * math.sqrt(var / n)
    return {"n": n, "diff": diff, "lower": lower, "margin": margin, "non_inferior": lower > -margin}


def median(xs: Iterable[float]) -> float | None:
    v = sorted(xs)
    if not v:
        return None
    m = len(v) // 2
    return float(v[m]) if len(v) % 2 else (v[m - 1] + v[m]) / 2


def percentile(xs: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..100)."""
    v = sorted(xs)
    if not v:
        return None
    k = max(1, math.ceil(q / 100 * len(v)))
    return float(v[k - 1])


def describe(passed: int, n: int) -> dict:
    """One family's line: n, passed, rate, Wilson interval, and what this n cannot show, in plain words."""
    ci = wilson(passed, n)
    out = {"n": n, "passed": passed, "rate": (passed / n) if n else None,
           "wilson95": [round(ci[0], 4), round(ci[1], 4)] if ci else None}
    if n == 0:
        out["cannot_show"] = "nothing ran, so nothing is known"
    elif passed == n:
        b = zero_failure_bound(n)
        out["cannot_show"] = (f"{n} of {n} passing only bounds the failure rate below {b * 100:.1f}% "
                              f"(one-sided 95%); it does not show zero failures")
    else:
        out["cannot_show"] = (f"the true pass rate on cases like these could be anywhere from {ci[0] * 100:.1f}% "
                              f"to {ci[1] * 100:.1f}%")
    return out
