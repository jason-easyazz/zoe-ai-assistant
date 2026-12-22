"""stats.py against hand-worked values (docs/research/zoe-evolution-2026-12-21.md section 8.4 and lane 10 section 3)."""
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stats  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from guards import each  # noqa: E402


@pytest.mark.parametrize("c,n,lo,hi", [
    (20, 20, 0.839, 1.000),
    (19, 20, 0.764, 0.991),
    (73, 81, 0.817, 0.949),
    (12, 13, 0.667, 0.986),
    (44, 44, 0.920, 1.000),
    (40, 44, 0.788, 0.964),
])
def test_wilson_matches_published_values(c, n, lo, hi):
    a, b = stats.wilson(c, n)
    assert round(a, 3) == pytest.approx(lo, abs=0.0015)
    assert round(b, 3) == pytest.approx(hi, abs=0.0015)


def test_wilson_by_hand_for_one_of_two():
    # p=0.5, n=2, z=1.96: centre (0.5 + 0.9604) / 1.9208 ; half 1.96*sqrt(0.125 + 0.2401) / 1.9208
    z = stats.Z95
    centre = (0.5 + z * z / 4) / (1 + z * z / 2)
    half = z * math.sqrt(0.25 / 2 + z * z / 16) / (1 + z * z / 2)
    a, b = stats.wilson(1, 2)
    assert a == pytest.approx(centre - half) and b == pytest.approx(centre + half)


def test_wilson_empty_and_invalid():
    assert stats.wilson(0, 0) is None
    with pytest.raises(ValueError):
        stats.wilson(3, 2)


@pytest.mark.parametrize("n,bound", [(20, 0.139), (44, 0.066), (100, 0.0295), (300, 0.0099)])
def test_zero_failure_bound(n, bound):
    assert stats.zero_failure_bound(n) == pytest.approx(bound, abs=0.0006)


def test_299_is_the_smallest_n_under_one_percent():
    assert stats.zero_failure_bound(299) < 0.01 <= stats.zero_failure_bound(298)


def test_sign_test_exact_values():
    assert stats.sign_test(5, 0)["p_one_sided"] == pytest.approx(1 / 32)
    assert stats.sign_test(7, 1)["p_one_sided"] == pytest.approx(9 / 256)
    assert stats.sign_test(9, 1)["p_one_sided"] == pytest.approx(11 / 1024)
    assert stats.sign_test(8, 2)["p_one_sided"] == pytest.approx(56 / 1024)   # NOT significant
    assert stats.sign_test(0, 0)["p_one_sided"] == 1.0
    assert stats.sign_test(1, 1)["p_two_sided"] == 1.0


@pytest.mark.parametrize("d,w", [(5, 5), (6, 6), (7, 7), (8, 7), (9, 8), (10, 9), (12, 10), (15, 12), (20, 15), (25, 18)])
def test_min_wins_table(d, w):
    assert stats.min_wins(d) == w


def test_below_five_discordant_nothing_is_better():
    each(range(0, 5), lambda d: stats.min_wins(d) is None, exactly=5, what="discordant counts")


def test_paired_counts_only_pairs_shared_ids():
    a = {"x": True, "y": False, "z": True, "only_a": True}
    b = {"x": True, "y": True, "z": False, "only_b": False}
    assert stats.paired_counts(a, b) == {"n": 3, "wins": 1, "losses": 1, "control_passed": 2, "candidate_passed": 2}


def test_minimum_evidence_numbers_are_the_smallest_that_could_ever_reach_95_percent():
    assert stats.min_discordant_for_superiority() == 5          # 0.5**4 = 0.0625 >= 0.05 > 0.5**5 = 0.03125
    assert stats.min_n_for_non_inferiority(0.05) == 72          # ln(0.025)/ln(0.95) = 71.92
    assert 1 - 0.025 ** (1 / 71) >= 0.05 > 1 - 0.025 ** (1 / 72)


def test_non_inferiority_one_matching_case_can_never_prove_anything():
    assert stats.non_inferiority(1, 0, 0, 0.05)["verdict"] == stats.CANNOT_SAY        # the reported bug
    assert stats.non_inferiority(1, 0, 0, 0.05)["non_inferior"] is False


NI_TABLE = [
    # (n, wins, losses, verdict)                  case
    (0, 0, 0, "cannot_say"),                     # n = 0
    (1, 0, 0, "cannot_say"),                     # n = 1
    (20, 0, 0, "cannot_say"),                    # 0 discordant, small n
    (71, 0, 0, "cannot_say"),                    # just below the minimum, best possible data
    (72, 0, 0, "non_inferior"),                  # just at the minimum: all-pass (or all-fail) both arms, exact bound
    (500, 0, 0, "non_inferior"),                 # 0 discordant, large n: exact Clopper-Pearson, not a collapsed Wald
    (72, 0, 72, "not_shown"),                    # all losses
    (300, 23, 22, "not_shown"),                  # balanced flips, too few cases for a 5-point margin exactly
    (1000, 60, 58, "non_inferior"),
]


@pytest.mark.parametrize("n,w,l,verdict", NI_TABLE)
def test_non_inferiority_boundary_table(n, w, l, verdict):
    assert stats.non_inferiority(n, w, l, 0.05)["verdict"] == verdict


SUP_TABLE = [
    (0, 0, "cannot_say"), (1, 0, "cannot_say"), (4, 0, "cannot_say"),   # below 5 discordant pairs
    (0, 4, "cannot_say"), (5, 0, "better"), (0, 5, "worse"), (3, 3, "no_difference_shown"),
    (8, 2, "no_difference_shown"), (9, 1, "better"),
]


@pytest.mark.parametrize("w,l,verdict", SUP_TABLE)
def test_superiority_boundary_table(w, l, verdict):
    assert stats.superiority(w, l)["verdict"] == verdict


def test_no_verdict_but_cannot_say_below_the_minimum_for_any_input():
    for d in each(range(0, stats.min_discordant_for_superiority()), exactly=5, what="discordant counts"):
        for w in range(0, d + 1):
            assert stats.superiority(w, d - w)["verdict"] == stats.CANNOT_SAY
    need = stats.min_n_for_non_inferiority(0.05)
    for n in each(range(0, need), exactly=72, what="case counts below the minimum"):
        grid = {(0, 0), (n, 0), (0, n), (n // 2, n // 2), (n // 3, 0), (0, n // 3), (1, 0) if n else (0, 0)}
        for w, l in each(grid, what="grid points"):
            if w + l <= n:
                assert stats.non_inferiority(n, w, l, 0.05)["verdict"] == stats.CANNOT_SAY, (n, w, l)


def test_exact_bounds_match_hand_values():
    assert stats.cp_upper(0, 20, 0.05) == pytest.approx(1 - 0.05 ** (1 / 20), abs=1e-9)
    assert stats.cp_lower(20, 20, 0.05) == pytest.approx(0.05 ** (1 / 20), abs=1e-9)


def test_median_and_percentile():
    assert stats.median([3, 1, 2]) == 2
    assert stats.median([4, 1, 2, 3]) == 2.5
    assert stats.median([]) is None
    assert stats.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9


def test_describe_says_what_it_cannot_show():
    assert "below 13.9%" in stats.describe(20, 20)["cannot_show"]
    assert "anywhere from 76.4%" in stats.describe(19, 20)["cannot_show"]
    assert stats.describe(0, 0)["wilson95"] is None
