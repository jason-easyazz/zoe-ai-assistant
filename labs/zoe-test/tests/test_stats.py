"""stats.py against hand-worked values (docs/research/zoe-evolution-2026-12-21.md section 8.4 and lane 10 section 3)."""
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stats  # noqa: E402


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
    assert all(stats.min_wins(d) is None for d in range(0, 5))


def test_paired_counts_only_pairs_shared_ids():
    a = {"x": True, "y": False, "z": True, "only_a": True}
    b = {"x": True, "y": True, "z": False, "only_b": False}
    assert stats.paired_counts(a, b) == {"n": 3, "wins": 1, "losses": 1, "control_passed": 2, "candidate_passed": 2}


def test_non_inferiority_half_width_at_zero_difference():
    # 300 cases, 15% discordant split evenly: half-width 1.645*sqrt(0.15/300) = 3.68 points
    r = stats.non_inferiority(300, 23, 22, margin=0.05)
    assert r["lower"] == pytest.approx((1 / 300) - 1.6449 * math.sqrt((45 / 300 - (1 / 300) ** 2) / 300), abs=1e-4)
    assert r["non_inferior"] is True
    small = stats.non_inferiority(44, 4, 4, margin=0.05)   # 9.6-point half-width cannot show a 5-point margin
    assert small["non_inferior"] is False


def test_median_and_percentile():
    assert stats.median([3, 1, 2]) == 2
    assert stats.median([4, 1, 2, 3]) == 2.5
    assert stats.median([]) is None
    assert stats.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9


def test_describe_says_what_it_cannot_show():
    assert "below 13.9%" in stats.describe(20, 20)["cannot_show"]
    assert "anywhere from 76.4%" in stats.describe(19, 20)["cannot_show"]
    assert stats.describe(0, 0)["wilson95"] is None
