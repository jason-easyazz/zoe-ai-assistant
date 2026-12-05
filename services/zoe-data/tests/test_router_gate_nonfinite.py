"""Stage 1 abstains on a non-finite head confidence (NaN compared false both ways and slipped past the gate).

The sidecar is faked and must never be reached for a non-finite confidence; the finite truth table pins the live behaviour
unchanged (gate 0.5, floor 0.70, defaults)."""
import pytest

np = pytest.importorskip("numpy")
router_two_stage = pytest.importorskip("router_two_stage")

pytestmark = pytest.mark.ci_safe

VEC = np.ones(4, dtype=np.float32)
CLASSES = ("calendar", "chat", "people", "reminders")


class _Head:
    def __init__(self, probs):
        self.classes_ = np.asarray(CLASSES)
        self._probs = np.asarray(probs, dtype=np.float64)

    def predict_proba(self, X):
        return self._probs.reshape(1, -1)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("ZOE_ROUTER_HEAD_MIN_CONF", "ZOE_ROUTER_TWO_STAGE_GATE"):
        monkeypatch.delenv(k, raising=False)


def _arm(monkeypatch, probs):
    monkeypatch.setattr(router_two_stage, "_HEAD", _Head(probs))
    monkeypatch.setattr(router_two_stage, "_HEAD_FAILED", False)
    calls = []
    monkeypatch.setattr(router_two_stage, "_post_sidecar", lambda t, g: calls.append(t) or "call:show_calendar{}")
    return calls


# "people" (index 2) is the top class and its confidence is the odd value: NaN and +inf both win the head's argmax over the
# finite 0.1 entries, so the odd value IS the selected confidence. (-inf can never be selected over a finite entry and was
# always below the gate, so it is not a case of this fix: it sits in the unchanged truth table below.)
@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_confidence_is_gated_in_gate_reason_decide_and_head_verdict(monkeypatch, bad):
    assert router_two_stage.gate_reason("people", bad) == "below_gate"
    calls = _arm(monkeypatch, [0.1, 0.0, bad, 0.1])
    assert int(np.argmax(np.asarray([0.1, 0.0, bad, 0.1]))) == 2      # the odd value is the one the head selects
    d = router_two_stage.decide("anything", VEC)
    assert d["gated"] is True and d["reason"] == "below_gate" and d["tool"] is None and d["domain"] == "chat"
    assert calls == []                                    # no tool decode was paid for
    v = router_two_stage.head_verdict(VEC)
    assert v["gated"] is True and v["reason"] == "below_gate" and v["domain"] == "chat"


def test_control_a_finite_confident_head_still_reaches_the_tool_decode(monkeypatch):
    calls = _arm(monkeypatch, [0.05, 0.0, 0.9, 0.05])
    d = router_two_stage.decide("anything", VEC)
    assert d["gated"] is False and calls == ["anything"]
    assert router_two_stage.head_verdict(VEC)["gated"] is False


@pytest.mark.parametrize("top,conf,want", [
    ("chat", 0.99, "chat_top"), ("chat", float("nan"), "chat_top"),
    ("people", float("-inf"), "below_gate"), ("people", -0.1, "below_gate"), ("people", 0.0, "below_gate"), ("people", 0.4999, "below_gate"),
    ("people", 0.5, "low_conf"), ("people", 0.5371, "low_conf"), ("people", 0.6999, "low_conf"),
    ("people", 0.70, None), ("people", 0.93, None), ("people", 1.0, None),
])
def test_finite_confidence_truth_table_is_unchanged(top, conf, want):
    assert router_two_stage.gate_reason(top, conf) == want
