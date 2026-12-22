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


def _pmf(i: int, n: int, p: float) -> float:
    """Binomial probability of exactly i in n, in log space (no overflow at large n)."""
    if p <= 0.0:
        return 1.0 if i == 0 else 0.0
    if p >= 1.0:
        return 1.0 if i == n else 0.0
    return math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                    + i * math.log(p) + (n - i) * math.log1p(-p))


def binom_tail_ge(k: int, n: int, p: float = 0.5) -> float:
    """P(X >= k) for X ~ Binomial(n, p), exact."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    if p == 0.5 and n <= 1000:
        return math.fsum(math.comb(n, i) for i in range(k, n + 1)) / 2 ** n   # exact rational for the sign test
    return min(1.0, math.fsum(_pmf(i, n, p) for i in range(k, n + 1)))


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


# ── verdicts: better / not worse / cannot say ────────────────────────────────────────────────────────────────────────
#
# EVERY verdict goes through `_gate`, the one minimum-evidence rule: below the smallest amount of evidence at which the
# test could reach its stated confidence AT ALL (even with the most favourable possible data), the verdict is
# "cannot_say", whatever the input. Above it, the verdict comes from an EXACT method that stays valid when there is no
# discordance (no Wald interval that collapses to zero width), so degenerate data (n=0, n=1, all-pass or all-fail in
# both arms, zero discordant pairs) can never produce a positive verdict by arithmetic accident.

CANNOT_SAY = "cannot_say"
ALPHA = 0.05


def binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), exact."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    return min(1.0, math.fsum(_pmf(i, n, p) for i in range(0, k + 1)))


def cp_upper(k: int, n: int, alpha: float) -> float:
    """Clopper-Pearson one-sided upper bound u on a rate after k events in n: P(X <= k | n, u) = alpha (exact)."""
    if k >= n:
        return 1.0
    lo, hi = k / n, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if binom_cdf(k, n, mid) > alpha else (lo, mid)
    return hi


def cp_lower(k: int, n: int, alpha: float) -> float:
    """Clopper-Pearson one-sided lower bound l on a rate after k events in n: P(X >= k | n, l) = alpha (exact)."""
    if k <= 0:
        return 0.0
    lo, hi = 0.0, k / n
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if binom_tail_ge(k, n, mid) < alpha else (lo, mid)
    return lo


def _gate(enough: bool, decide) -> str:
    """THE minimum-evidence rule every verdict passes: no verdict at all below the minimum; above it, the exact test."""
    return decide() if enough else CANNOT_SAY


def min_discordant_for_superiority(alpha: float = ALPHA) -> int:
    """Smallest number of discordant pairs at which the exact one-sided sign test can reach `alpha` at all: all d of d
    discordant pairs won gives p = 0.5**d, so d is the smallest with 0.5**d < alpha (5 at alpha 0.05: 1/32 = 0.031)."""
    d = 1
    while 0.5 ** d >= alpha:
        d += 1
    return d


def superiority(wins: int, losses: int, alpha: float = ALPHA) -> dict:
    """Candidate vs control on the same cases, exact one-sided sign test on the discordant pairs. Verdict: "better",
    "worse", "no_difference_shown", or "cannot_say" below the minimum number of discordant pairs."""
    d = wins + losses
    st = sign_test(wins, losses)

    def decide():
        if st["p_one_sided"] < alpha:
            return "better"
        if binom_tail_ge(losses, d) < alpha:
            return "worse"
        return "no_difference_shown"
    return {**st, "min_discordant": min_discordant_for_superiority(alpha),
            "verdict": _gate(d >= min_discordant_for_superiority(alpha), decide)}


def min_n_for_non_inferiority(margin: float, alpha: float = ALPHA) -> int:
    """Smallest number of paired cases at which non-inferiority at `margin` can be shown at all: with the best possible
    data (no losses) the exact bound below is -cp_upper(0, n, alpha/2) = -(1 - (alpha/2)**(1/n)), which beats -margin
    only when n > ln(alpha/2) / ln(1 - margin) (72 at margin 0.05, alpha 0.05)."""
    if not 0 < margin < 1:
        raise ValueError("margin must be between 0 and 1")
    return math.floor(math.log(alpha / 2) / math.log(1 - margin)) + 1


def non_inferiority(n: int, wins: int, losses: int, margin: float, alpha: float = ALPHA) -> dict:
    """Paired non-inferiority against a margin declared BEFORE the run. EXACT and conservative: the difference
    p(win) - p(loss) is bounded below by cp_lower(wins, n, alpha/2) - cp_upper(losses, n, alpha/2) (Clopper-Pearson with
    a Bonferroni split, so the bound holds jointly at 1 - alpha and stays valid at zero discordance, unlike a Wald
    interval). Verdict: "non_inferior" if that bound is above -margin, "not_shown" otherwise, "cannot_say" below the
    minimum n. "not shown" is never "worse"."""
    if n < 0 or wins < 0 or losses < 0 or wins + losses > n:
        raise ValueError("counts out of range")
    need = min_n_for_non_inferiority(margin, alpha)
    lower = (cp_lower(wins, n, alpha / 2) - cp_upper(losses, n, alpha / 2)) if n > 0 else None
    verdict = _gate(n >= need, lambda: "non_inferior" if lower > -margin else "not_shown")
    return {"n": n, "diff": (wins - losses) / n if n else None, "lower": lower, "margin": margin, "min_n": need,
            "verdict": verdict, "non_inferior": verdict == "non_inferior"}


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
