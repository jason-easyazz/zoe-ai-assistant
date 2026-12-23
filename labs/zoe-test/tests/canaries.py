"""Planted canaries for ABSENCE assertions (not a test file).

"X never appears in the output" proves nothing unless X was actually fed into the run. So every absence assertion in
this lab goes through `Ledger.prove_absent`:
  * a canary is a distinctive string made for one CHANNEL (`new`): the preflight's marker, an operator input, a fake
    response body, an error body, case text...;
  * the run must DELIVER it: a fake counts it when it sends or returns it (`wire` wraps a transport and scans every
    request and response; `scan` counts it in a file or argv the run reads; `deliver` records it by hand);
  * `prove_absent` raises CanaryNotDelivered (a test error, never a pass) for any canary that was never delivered,
    and fails if any delivered canary appears in the outputs named.
`prove_absent_once(canary, delivered_in=..., outputs=...)` is the one-shot form for a fixed marker.
A canary made for a FIELD (`new(channel, field=...)`) additionally needs that field PROVED rendering a known-good value
first (`shown`), or declared not rendered (`not_shown`, which fails if planting ANY value changes any output at all,
after `normalise`); otherwise
prove_absent raises FieldNeverShown, so "absent" is never asserted for a field that was never seen reaching output."""
from __future__ import annotations

import json
import secrets
from collections import Counter
from pathlib import Path


class CanaryNotDelivered(Exception):
    """An absence was asked of a canary the run never received: the assertion would be vacuous."""


class FieldNeverShown(Exception):
    """An absence was asked of a canary planted in a FIELD that was never shown rendering a known-good value (and is not
    declared not-rendered): the field may simply not reach the output, so its absence would be vacuous."""


class FieldShown(Exception):
    """A field declared NOT rendered did render its known-good value: move it to the rendered set."""


def _text(x) -> str:
    if isinstance(x, Path):
        return x.read_text(encoding="utf-8", errors="replace") if x.exists() else ""
    if isinstance(x, (bytes, bytearray)):
        return bytes(x).decode("utf-8", "replace")
    if isinstance(x, str):
        return x
    try:
        return json.dumps(x, default=str)
    except (TypeError, ValueError):
        return str(x)


class Ledger:
    def __init__(self):
        self.channel: dict[str, str] = {}
        self.delivered: Counter = Counter()
        self.field_of: dict[str, object] = {}      # canary -> the field it was planted in
        self.fields_shown: set = set()             # fields proved rendering a known-good value
        self.not_rendered: set = set()             # fields declared, and proved, not rendered

    def new(self, channel: str, field=None) -> str:
        """A canary: lowercase letters and digits only, so it fits every id / label / conversation-id shape. With a
        `field`, prove_absent requires that field to be proved rendering first (`shown`) or declared not rendered."""
        c = "zqc" + "".join(ch for ch in channel.lower() if ch.isalnum())[:8] + secrets.token_hex(5)
        self.channel[c] = channel
        if field is not None:
            self.field_of[c] = field
        return c

    def shown(self, field, token, good_outputs: dict, baseline_outputs: dict) -> None:
        """RENDER PROOF: with the known-good value planted, the known-good `token` occurs a DIFFERENT number of times in
        the NORMALISED outputs than in the baseline (it appears, or a rendered line it decides disappears); with `token`
        None, the normalised outputs themselves differ (the field visibly changes a number, a verdict or the exit).
        Raises FieldNeverShown if not."""
        if not _changed(token, good_outputs, baseline_outputs):
            raise FieldNeverShown(f"{field}: its known-good value never shows in the output ({token!r})")
        self.fields_shown.add(field)

    def not_shown(self, field, planted_outputs: dict, baseline_outputs: dict) -> None:
        """A field DECLARED not rendered: with a value planted in it, every output (and the exit) is IDENTICAL to the
        baseline's after `normalise`, byte for byte. No token is searched for: a planted flag that only removes a line,
        or changes a count or a verdict, is a change. Call it once per planted value; any change raises FieldShown."""
        a, b = normalise(planted_outputs), normalise(baseline_outputs)
        if a != b:
            moved = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            raise FieldShown(f"{field}: declared not rendered, but planting a value changes {moved}")
        self.not_rendered.add(field)

    def deliver(self, canary: str, n: int = 1) -> None:
        assert canary in self.channel, "not a canary of this ledger"
        self.delivered[canary] += n

    def scan(self, *things) -> None:
        """Count every canary of this ledger found in what the run is given (a file, argv, a body)."""
        for t in things:
            text = _text(t).lower()
            for c in self.channel:
                if c in text:
                    self.delivered[c] += 1

    def wire(self, transport):
        """A transport that counts canaries in every request it sends and every response it returns."""
        def call(method, url, headers, data, timeout):
            self.scan(url, json.dumps(headers or {}), data or b"")
            code, body = transport(method, url, headers, data, timeout)
            self.scan(body)
            return code, body
        return call

    def prove_absent(self, outputs: dict, only=None) -> None:
        names = list(only) if only is not None else list(self.channel)
        missing = [self.channel[c] for c in names if self.delivered[c] == 0]
        if missing:
            raise CanaryNotDelivered(f"never delivered into the run, so their absence proves nothing: {missing}")
        unproved = [self.field_of[c] for c in names if c in self.field_of
                    and self.field_of[c] not in self.fields_shown | self.not_rendered]
        if unproved:
            raise FieldNeverShown(f"absence asked for fields never shown rendering (or declared not rendered): "
                                  f"{unproved}")
        for where, out in outputs.items():
            text = _text(out).lower()
            for c in names:
                assert c not in text, f"canary for {self.channel[c]!r} leaked into {where}"


def normalise(outs: dict) -> dict:
    """The outputs with EXACTLY what differs between two scorings of identical input replaced: the scorecard's
    `generated` stamp (read from the json output's own `generated` field, replaced wherever it occurs) and the date the
    md title takes from it. Found by scoring the baseline twice at two clock readings (test_rendered_fields pins that
    the normalised outputs are then equal and that nothing else differed). No other line is dropped."""
    try:
        g = json.loads(_text(outs.get("json", "")))["generated"]
    except (ValueError, TypeError, KeyError):
        g = None
    out = {}
    for k, v in outs.items():
        t = _text(v)
        if isinstance(g, str) and g:
            t = t.replace(g, "<generated>").replace(f"scorecard {g[:10]} (v1)", "scorecard <date> (v1)")
        out[k] = t
    return out


def _changed(token, good: dict, base: dict) -> bool:
    g, b = normalise(good), normalise(base)
    if token is None:
        return g != b
    return sum(o.count(token) for o in g.values()) != sum(o.count(token) for o in b.values())


def prove_absent_once(canary: str, *, delivered_in: list, outputs: dict, case_insensitive: bool = True) -> None:
    """One fixed canary: it must be in at least one input the run was given, and in none of the outputs."""
    norm = (lambda t: t.lower()) if case_insensitive else (lambda t: t)
    c = norm(canary)
    if not any(c in norm(_text(x)) for x in delivered_in):
        raise CanaryNotDelivered(f"{canary!r} was never delivered into the run: its absence proves nothing")
    for where, out in outputs.items():
        assert c not in norm(_text(out)), f"{canary!r} leaked into {where}"
