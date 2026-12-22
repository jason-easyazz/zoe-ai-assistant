"""Planted canaries for ABSENCE assertions (not a test file).

"X never appears in the output" proves nothing unless X was actually fed into the run. So every absence assertion in
this lab goes through `Ledger.prove_absent`:
  * a canary is a distinctive string made for one CHANNEL (`new`): the preflight's marker, an operator input, a fake
    response body, an error body, case text...;
  * the run must DELIVER it: a fake counts it when it sends or returns it (`wire` wraps a transport and scans every
    request and response; `scan` counts it in a file or argv the run reads; `deliver` records it by hand);
  * `prove_absent` raises CanaryNotDelivered (a test error, never a pass) for any canary that was never delivered,
    and fails if any delivered canary appears in the outputs named.
`prove_absent_once(canary, delivered_in=..., outputs=...)` is the one-shot form for a fixed marker."""
from __future__ import annotations

import json
import secrets
from collections import Counter
from pathlib import Path


class CanaryNotDelivered(Exception):
    """An absence was asked of a canary the run never received: the assertion would be vacuous."""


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

    def new(self, channel: str) -> str:
        """A canary: lowercase letters and digits only, so it fits every id / label / conversation-id shape."""
        c = "zqc" + "".join(ch for ch in channel.lower() if ch.isalnum())[:8] + secrets.token_hex(5)
        self.channel[c] = channel
        return c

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
        for where, out in outputs.items():
            text = _text(out).lower()
            for c in names:
                assert c not in text, f"canary for {self.channel[c]!r} leaked into {where}"


def prove_absent_once(canary: str, *, delivered_in: list, outputs: dict, case_insensitive: bool = True) -> None:
    """One fixed canary: it must be in at least one input the run was given, and in none of the outputs."""
    norm = (lambda t: t.lower()) if case_insensitive else (lambda t: t)
    c = norm(canary)
    if not any(c in norm(_text(x)) for x in delivered_in):
        raise CanaryNotDelivered(f"{canary!r} was never delivered into the run: its absence proves nothing")
    for where, out in outputs.items():
        assert c not in norm(_text(out)), f"{canary!r} leaked into {where}"
