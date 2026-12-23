"""Guards against EMPTY-COLLECTION TRUTH (not a test file): `all([])` is True and a loop over nothing asserts nothing,
so every "for each item, X holds" assertion in this lab goes through `each`. It refuses to pass on fewer items than
it is told to expect (`at_least`, default 1) or on any count other than `exactly`, then checks the predicate on every
item and names the ones that fail. It returns the items, so a loop can iterate the checked list."""


def each(seq, pred=None, *, at_least: int = 1, exactly: int | None = None, what: str = "items"):
    items = list(seq)
    if exactly is not None:
        assert len(items) == exactly, f"expected exactly {exactly} {what}, got {len(items)}: the check would not mean it"
    else:
        assert len(items) >= at_least, f"expected at least {at_least} {what}, got {len(items)}: the check would be vacuous"
    if pred is not None:
        bad = [x for x in items if not pred(x)]
        assert not bad, f"{len(bad)} of {len(items)} {what} fail: {bad[:3]}"
    return items
