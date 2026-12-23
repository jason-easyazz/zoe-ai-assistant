"""The full cleanup sequence one made-up user's requests must END with (not a test file): the settle (ONE
capture-status read for a user that never sent a chat turn, TWO equal idle reads for one that did:
runner.settle_capture), the conversation list (plus delete(s) and a re-list when one was left), then both forgets."""
CAPTURE = ("GET", "/api/memories/capture-status")


def settle_reads(chatted: bool) -> int:
    return 2 if chatted else 1


def ends_with_full_cleanup(routes: list, chatted: bool) -> bool:
    """`routes`: one user's requests, in order, as (method, template) tuples or lists."""
    import fakeconv
    rs = [tuple(r) if r is not None else None for r in routes]
    lst, dele, fgt = fakeconv.LIST, fakeconv.DELETE, fakeconv.FORGET
    if len(rs) < 2 or rs[-2:] != [fgt, fgt]:
        return False
    i = len(rs) - 3
    if i < 0 or rs[i] != lst:
        return False
    i -= 1
    if i >= 0 and rs[i] == dele:                 # a conversation was left: delete(s), then that re-list came after
        while i >= 0 and rs[i] == dele:
            i -= 1
        if i < 0 or rs[i] != lst:
            return False
        i -= 1
    n = settle_reads(chatted)
    caps = rs[max(0, i - n + 1):i + 1]
    before = rs[i - n] if i - n >= 0 else None
    return caps == [CAPTURE] * n and before != CAPTURE
