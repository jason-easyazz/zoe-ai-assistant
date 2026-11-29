"""The owner's Memories page: each row's STAGE, WHERE IT CAME FROM, its mute mark, and the "Let go" list (GET /api/memories/mine).

Read-only fields over columns the store already holds, shown to the row's OWNER only. One group per promise, each with the
negative control that was run (the wall broken by hand -> the test went red -> restored):

  stage      the four labels come from the stored authority class only; an unknown class is the weakest stage
             (control: ``stage_of`` returning "told" for every class -> test_stage_is_the_stored_class_only went red)
  came_from  the owner's own quoted words, the channel and the day; a source the own-words wall will not quote (another
             speaker, a curator, a transcript pass) gives day + channel only; no source = ``kept`` False
             (control: ``came_from`` using the raw ``source_excerpt`` instead of ``owner_quote`` ->
             test_another_speakers_words_never_ship went red)
  owner      another member, a guest, or no session never gets these fields (the identity wall of GET /mine; control: the
             ``_owns`` check in ``read_let_go`` removed -> test_let_go_is_own_rows_only went red)
  let go     superseded / archived rows with a closed-list reason; a forgotten row and a private-class row are never listed
             (control: ``pa.sensitive_classes`` skip removed -> test_let_go_never_lists_a_private_row went red;
             "rejected" added to LET_GO_STATUSES -> test_a_forgotten_row_is_never_let_go went red)
  mute       ``muted`` only when ZOE_RESTRAINT enforces; in shadow the key is absent (a recorded mute that does not bite is not
             "muted"); control: the mode check in ``_enforced_mutes`` removed -> test_shadow_mode_says_nothing_about_mutes went red

Synthetic data only (``demo_bar_`` ids and invented words), fake Chroma (``ci_safe``).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import memory_authority as auth
import memory_space
from test_memory_space import GUEST, H, ME, ME_USER, OTHER, as_member, put, row_id, run, svc, _env  # noqa: F401

pytestmark = pytest.mark.ci_safe

LIKE = "I like dark roast coffee with oat milk."
LIKE_SAID = "honestly I like dark roast coffee with oat milk"
SHED = "I keep my bike in the shed behind the garage."
TEA = "I drink peppermint tea in the evening."
TEA_NEEDLE = "peppermint"
OTHERS_WORDS = "Quillfeather said the ferry to Wexmoor leaves at nine"


def _items(data):
    return [it for g in data.get("groups", []) for it in g.get("items", [])]


def _item(data, needle):
    return next(it for it in _items(data) if needle in it["text"])


def _set_meta(svc, rid, **kw):
    text, meta = svc._col.rows[rid]
    meta.update(kw)
    svc._col.rows[rid] = (text, meta)


# ── stage ──────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("meta,want", [
    ({"authority_class": auth.CURATED, "origin": "curator"}, "added"),
    ({"authority_class": auth.OPERATOR}, "added"),
    ({"authority_class": auth.USER_CONFIRMED, "source": "review_ui"}, "confirmed"),
    ({"authority_class": auth.USER_STATED, "source": "chat_regex"}, "told"),
    # a stored basis never promotes: the page says what the CLASS says (a derived row is "I noticed" whatever its basis)
    ({"authority_class": auth.USER_STATED_DERIVED, "authority_basis": auth.VERBATIM_BASIS}, "noticed"),
    ({"authority_class": auth.USER_STATED_DERIVED, "authority_basis": auth.CORRECTION_BASIS}, "noticed"),
    ({"authority": auth.USER_STATED}, "told"),
    ({"authority": auth.USER_CONFIRMED}, "confirmed"),
    ({"authority": auth.INFERRED}, "noticed"),
    ({"authority_class": auth.USER_STATED_DERIVED, "origin": "omi_review"}, "noticed"),   # an origin never promotes
    ({"origin": "omi_review", "source": "omi_review"}, "noticed"),                      # no stored class at all
    ({"origin": "curator", "source": "curator"}, "noticed"),
    ({"source": "review_ui"}, "noticed"),        # row_class() would INFER user_confirmed from this writer: not used here
    ({"authority_class": auth.USER_UNVERIFIED, "source": "voice"}, "noticed"),
    ({"authority_class": auth.MODEL_FROM_TRANSCRIPT}, "noticed"),
    ({"authority_class": "made_up_class"}, "noticed"),
    # an unknown stored class is the weakest stage, never a fall-back to a stronger stored ``authority``
    ({"authority_class": "made_up_class", "authority": auth.USER_STATED}, "noticed"),
    ({"authority_class": "made_up_class", "authority": auth.USER_CONFIRMED}, "noticed"),
    ({}, "noticed"),
    (None, "noticed"),
])
def test_stage_is_the_stored_class_only(meta, want):
    """Controls run: ``stored_class`` promoting ``user_stated_derived`` on a ``PROMOTED_BASES`` basis -> the two basis rows red;
    ``stored_class`` falling through to ``authority`` for an unknown ``authority_class`` -> the two made_up_class rows red."""
    assert memory_space.stage_of(SimpleNamespace(meta=meta, cls="user_confirmed", origin="curator")) == want
    assert memory_space.STAGE_LABELS[want]
    assert len(set(memory_space.STAGE_LABELS.values())) == 4


@pytest.mark.parametrize("origin", ["omi_review", "curator", "review_ui"])
def test_a_promoting_origin_with_no_stored_class_is_i_noticed_end_to_end(svc, origin):
    """Through gather and the route: a row whose stored class is gone but whose writer/origin would promote it (row_class() infers
    from the writer) is "I noticed". Control run: ``stage_of`` reading ``row_class(meta)`` instead of ``stored_class`` -> red."""
    put(svc, SHED)
    rid = row_id(svc, ME, "bike")
    text, meta = svc._col.rows[rid]
    for k in ("authority_class", "authority", "authority_basis"):
        meta.pop(k, None)
    meta.update(origin=origin, source=origin)
    svc._col.rows[rid] = (text, meta)
    it = _item(as_member().get("/api/memories/mine", headers=H).json(), "bike")
    assert it["stage"] == "noticed" and it["stage_label"] == "I noticed"


def test_a_chat_row_is_you_told_me_with_your_words(svc):
    put(svc, LIKE, source_excerpt=LIKE_SAID)
    data = as_member().get("/api/memories/mine", headers=H).json()
    it = _item(data, "coffee")
    assert it["stage"] == "told" and it["stage_label"] == "You told me"
    src = it["came_from"]
    assert src["kept"] is True and src["channel"] == "chat" and src["channel_label"] == "In chat"
    assert "dark roast" in src["quote"] and src["day"]


def test_a_row_with_no_source_says_so(svc):
    put(svc, SHED)
    rid = row_id(svc, ME, "bike")
    _set_meta(svc, rid, source_excerpt="", user_turn_id="")
    src = _item(as_member().get("/api/memories/mine", headers=H).json(), "bike")["came_from"]
    assert src["kept"] is False and src["quote"] == ""


def test_another_speakers_words_never_ship(svc):
    """A row of MINE whose stored excerpt is a pendant recording (another speaker's words): day + channel, never the words."""
    put(svc, SHED)
    rid = row_id(svc, ME, "bike")
    _set_meta(svc, rid, source="omi_review", origin="omi_review", source_excerpt=OTHERS_WORDS)
    r = as_member().get("/api/memories/mine", headers=H)
    assert r.status_code == 200
    assert "Quillfeather" not in r.text and "Wexmoor" not in r.text
    src = _item(r.json(), "bike")["came_from"]
    assert src["kept"] is True and src["quote"] == "" and src["channel"] == "pendant" and src["day"]


def test_a_curators_note_is_not_quoted(svc):
    put(svc, SHED)
    rid = row_id(svc, ME, "bike")
    _set_meta(svc, rid, source="curator", origin="curator", source_excerpt=OTHERS_WORDS)
    r = as_member().get("/api/memories/mine", headers=H)
    assert "Quillfeather" not in r.text


def test_voice_channel(svc):
    put(svc, SHED)
    _set_meta(svc, row_id(svc, ME, "bike"), source="voice_regex")
    assert _item(as_member().get("/api/memories/mine", headers=H).json(), "bike")["came_from"]["channel"] == "voice"


# ── owner only ─────────────────────────────────────────────────────────────────────────────────

def test_another_member_never_sees_my_sources(svc):
    put(svc, LIKE, source_excerpt=LIKE_SAID)
    r = as_member({"user_id": OTHER, "role": "user"}).get("/api/memories/mine", headers=H)
    assert r.status_code == 200
    assert "dark roast" not in r.text and "honestly" not in r.text


@pytest.mark.parametrize("user", [GUEST, {"user_id": ME, "role": "guest"}])
def test_a_guest_gets_no_stage_or_source(svc, user):
    put(svc, LIKE, source_excerpt=LIKE_SAID)
    r = as_member(user).get("/api/memories/mine", headers=H)
    assert r.status_code in (401, 403)
    for needle in ("came_from", "stage", "let_go", "honestly", "coffee"):
        assert needle not in r.text


def test_no_session_header_gets_nothing(svc):
    put(svc, LIKE, source_excerpt=LIKE_SAID)
    r = as_member().get("/api/memories/mine")
    assert r.status_code == 401 and "let_go" not in r.text


# ── let go ─────────────────────────────────────────────────────────────────────────────────────

def _retire(svc, needle, user=ME, **meta):
    rid = row_id(svc, user, needle)
    _set_meta(svc, rid, **meta)
    return rid


def test_a_replaced_row_is_let_go_with_its_reason(svc):
    put(svc, SHED)
    put(svc, LIKE)
    _retire(svc, "bike", status="superseded", superseded_by_id=row_id(svc, ME, "coffee"))
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert not any("bike" in it["text"] for it in _items(data)), "a retired row is not a current one"
    lg = data["let_go"]
    assert len(lg) == 1 and "bike" in lg[0]["text"]
    assert lg[0]["reason"] == "replaced" and lg[0]["reason_label"] == "Replaced"


def test_let_go_reasons_are_a_closed_list():
    now = 2_000_000_000.0
    f = memory_space.let_go_reason
    assert f({"status": "superseded"}, ME, now=now) == "replaced"
    assert f({"status": "archived", "duplicate_of": "x"}, ME, now=now) == "duplicate"
    assert f({"status": "archived", "expires_at": "2020-01-01T00:00:00Z"}, ME, now=now) == "expired"
    assert f({"status": "archived", "expires_at": now + 99}, ME, now=now) == ""
    assert f({"status": "archived", "reviewed_by": ME}, ME, now=now) == "by_you"
    assert f({"status": "archived", "reviewed_by": OTHER}, ME, now=now) == ""
    assert f({"status": "archived"}, ME, now=now) == ""          # no reason in the data = no reason shown
    assert f({"status": "rejected"}, ME, now=now) == ""
    assert set(memory_space.LET_GO_REASONS) == {"replaced", "duplicate", "expired", "by_you"}


def test_a_forgotten_row_is_never_let_go(svc):
    put(svc, SHED)
    _retire(svc, "bike", status="rejected", review_note="forget_memory_space")
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert data["let_go"] == [] and "bike" not in str(data)


@pytest.mark.parametrize("note", ["forget_topic", "forget_memory_space", "guardian_forget"])
def test_a_row_archived_by_a_forget_is_never_let_go(svc, note):
    """A topic forget archives its rows; with physical erase off (or failed) they stay archived, reviewed by the owner, with
    no entity-ledger entry - so only the forget mark keeps them out. Control run: ``_forget_marked`` returning False -> red
    (the text is back, labelled "Archived by you")."""
    put(svc, SHED)
    _retire(svc, "bike", status="archived", reviewed_by=ME, review_note=note)
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert data["let_go"] == [] and "bike" not in str(data)


def test_an_old_version_of_a_topic_forgotten_row_is_never_let_go(svc):
    """The older version of a value whose replacement a forget archived is forgotten with it. Control run: the
    ``_forget_marked`` clause removed from ``_head_is_live`` -> red."""
    put(svc, SHED)
    put(svc, LIKE)
    old, new = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee")
    _set_meta(svc, old, status="superseded", superseded_by_id=new)
    _set_meta(svc, new, status="archived", reviewed_by=ME, review_note="forget_topic")
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert data["let_go"] == [] and "bike" not in str(data) and "coffee" not in str(data)


@pytest.mark.parametrize("gone", [{"status": "archived", "reviewed_by": ME, "review_note": "forget_topic"}, {"status": "rejected"}, None])
def test_an_old_version_with_two_pointers_is_hidden_when_either_branch_is_forgotten(svc, gone):
    """A row can carry BOTH ``superseded_by_id`` and ``duplicate_of`` (a re-approved duplicate, later edited). The replaced
    branch reaches a live row; the duplicate branch reaches a forgotten one (forget-marked, rejected, or gone from the store):
    the old text is hidden. Control run: ``_head_is_live`` following only the first pointer it finds -> red."""
    put(svc, SHED)
    put(svc, LIKE)
    put(svc, TEA)
    old, live, dup = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee"), row_id(svc, ME, TEA_NEEDLE)
    _set_meta(svc, old, status="superseded", superseded_by_id=live, duplicate_of=dup if gone is not None else "no-such-row")
    if gone is not None:
        _set_meta(svc, dup, **gone)
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert not any("bike" in r["text"] for r in data["let_go"]), "one forgotten branch hides the old value"


def test_two_pointers_that_both_lead_to_live_rows_are_still_let_go(svc):
    """Over-caution guard: both branches alive (and meeting at the same live row) is not a loop and not hidden."""
    put(svc, SHED)
    put(svc, LIKE)
    put(svc, TEA)
    old, live, dup = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee"), row_id(svc, ME, TEA_NEEDLE)
    _set_meta(svc, dup, status="superseded", superseded_by_id=live)
    _set_meta(svc, old, status="superseded", superseded_by_id=live, duplicate_of=dup)
    lg = as_member().get("/api/memories/mine", headers=H).json()["let_go"]
    assert any("bike" in r["text"] for r in lg)


def test_a_loop_of_pointers_is_never_let_go(svc):
    put(svc, SHED)
    put(svc, LIKE)
    old, other = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee")
    _set_meta(svc, old, status="superseded", superseded_by_id=other)
    _set_meta(svc, other, status="superseded", duplicate_of=old)
    assert as_member().get("/api/memories/mine", headers=H).json()["let_go"] == []


def test_an_old_version_is_hidden_when_its_live_successor_names_a_forgotten_thing(svc, monkeypatch):
    """A forget of an entity that MISSED an approved successor: the ledger hides that row from every read (the second wall,
    ``_drop_forgotten``), so it is not "alive" and must not vouch for its older version. Control run: the approved batch added
    to ``known`` without ``_drop_forgotten`` -> the old text is back."""
    put(svc, SHED)
    put(svc, LIKE)
    old, new = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee")
    _set_meta(svc, old, status="superseded", superseded_by_id=new)
    real = memory_space.pa._drop_forgotten

    async def wall(user_id, items, text_of):            # the ledger names the thing the successor is about
        return [i for i in await real(user_id, items, text_of) if "coffee" not in (text_of(i) or "")]

    monkeypatch.setattr(memory_space.pa, "_drop_forgotten", wall)
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert data["let_go"] == [] and "bike" not in str(data.get("let_go"))


def test_a_note_archived_because_it_expired_is_let_go_as_expired(svc):
    """Route level: an archived row whose ``expires_at`` has passed is left out of every ordinary read, and is exactly what the
    "Expired" reason is for. Control run: ``read_let_go`` listing without ``include_expired`` -> the row never arrives."""
    put(svc, SHED)
    _retire(svc, "bike", status="archived", expires_at="2020-01-01T00:00:00+00:00")
    data = as_member().get("/api/memories/mine", headers=H).json()
    lg = data["let_go"]
    assert len(lg) == 1 and "bike" in lg[0]["text"] and lg[0]["reason"] == "expired" and lg[0]["reason_label"] == "Expired"
    assert not any("bike" in it["text"] for it in _items(data)), "an expired row is never a current one"


def test_an_expired_live_successor_does_not_vouch_for_its_old_version(svc):
    """The successor list is read the ordinary way: an approved row that has expired is not alive."""
    put(svc, SHED)
    put(svc, LIKE)
    old, new = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee")
    _set_meta(svc, old, status="superseded", superseded_by_id=new)
    _set_meta(svc, new, expires_at="2020-01-01T00:00:00+00:00")
    assert as_member().get("/api/memories/mine", headers=H).json()["let_go"] == []


def test_a_row_the_owner_archived_without_a_forget_is_still_let_go(svc):
    """Over-caution guard: an ordinary archive (no forget mark) keeps its place on the list."""
    put(svc, SHED)
    _retire(svc, "bike", status="archived", reviewed_by=ME, review_note="archived_in_review")
    lg = as_member().get("/api/memories/mine", headers=H).json()["let_go"]
    assert len(lg) == 1 and lg[0]["reason"] == "by_you"


def test_let_go_never_lists_a_private_row(svc):
    put(svc, "I have migraines most weeks and my doctor wants a scan.")
    _retire(svc, "migraines", status="superseded")
    r = as_member().get("/api/memories/mine", headers=H)
    assert r.json()["let_go"] == [] and "migraine" not in r.text.lower()


def test_let_go_never_lists_an_unanchored_guess(svc):
    """Control run: the unanchored skip in ``read_let_go`` removed -> this test went red."""
    put(svc, SHED)
    _retire(svc, "bike", status="archived", authority_basis="unanchored", source="digest", authority_class=auth.MODEL_FROM_TRANSCRIPT)
    assert as_member().get("/api/memories/mine", headers=H).json()["let_go"] == []


def test_let_go_is_own_rows_only(svc):
    """Another member's retired row - including one whose ``wing`` names me, which the store's user_id-OR-wing scope returns -
    never reaches my list (``pa._owns`` reads ``user_id`` first)."""
    put(svc, "My neighbour keeps a parrot called Biscuit.", user=OTHER)
    _retire(svc, "Biscuit", user=OTHER, status="superseded", wing=ME)
    r = as_member().get("/api/memories/mine", headers=H)
    assert r.json()["let_go"] == [] and "Biscuit" not in r.text


def test_a_failed_let_go_read_leaves_the_list_out_not_the_view(svc, monkeypatch):
    put(svc, SHED)

    async def boom(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(memory_space, "read_let_go", boom)
    r = as_member().get("/api/memories/mine", headers=H)
    assert r.status_code == 200 and "let_go" not in r.json() and "bike" in r.text


# ── mute ───────────────────────────────────────────────────────────────────────────────────────

def _mutes(monkeypatch, mode, mutes):
    import restraint

    monkeypatch.setattr(restraint, "mode", lambda: mode)

    async def listed(_uid):
        return mutes

    monkeypatch.setattr(restraint, "list_mutes_strict", listed)


def test_an_enforced_mute_marks_the_row(svc, monkeypatch):
    import restraint

    put(svc, SHED)
    put(svc, LIKE)
    _mutes(monkeypatch, "enforce", [restraint.Mute("m1", restraint.stems("bike shed"))])
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert _item(data, "bike")["muted"] is True
    assert _item(data, "coffee")["muted"] is False


def test_shadow_mode_says_nothing_about_mutes(svc, monkeypatch):
    import restraint

    put(svc, SHED)
    _mutes(monkeypatch, "shadow", [restraint.Mute("m1", restraint.stems("bike shed"))])
    assert "muted" not in _item(as_member().get("/api/memories/mine", headers=H).json(), "bike")


def test_a_failed_mute_read_is_unknown_not_unmuted(svc, monkeypatch):
    import restraint

    put(svc, SHED)
    monkeypatch.setattr(restraint, "mode", lambda: "enforce")

    async def boom(_uid):
        raise RuntimeError("db down")

    monkeypatch.setattr(restraint, "list_mutes_strict", boom)
    assert "muted" not in _item(as_member().get("/api/memories/mine", headers=H).json(), "bike")


# ── let go never shows an old value whose successor is gone ──────────────────────────────────────

def test_let_go_hides_an_old_version_whose_successor_was_forgotten(svc):
    """Belt and braces for rows forgotten BEFORE this fix (their old values are still superseded in the store): an old version
    is never shown when what replaced it is rejected or gone. Control run: the ``_head_is_live`` check removed -> red."""
    put(svc, SHED)
    put(svc, LIKE)
    old, new = row_id(svc, ME, "bike"), row_id(svc, ME, "coffee")
    _set_meta(svc, old, status="superseded", superseded_by_id=new)
    _set_meta(svc, new, status="rejected")
    assert "bike" not in as_member().get("/api/memories/mine", headers=H).text
    _set_meta(svc, old, superseded_by_id="row-that-is-gone")
    assert "bike" not in as_member().get("/api/memories/mine", headers=H).text


# ── round 9: a sensitive excerpt is never quoted; the let-go scan reads the store a fixed number of times ──────────

def test_a_public_row_never_quotes_a_sensitive_excerpt(svc):
    """A public row ("likes coffee") whose source sentence also held a health detail shows day + channel, never the words.
    Control: remove the ``_excerpt_is_sensitive`` check in ``came_from`` -> the quote (with the health clause) ships, red."""
    put(svc, LIKE, source_excerpt="honestly I like dark roast coffee with oat milk, and my migraine pills make me tired")
    r = as_member().get("/api/memories/mine", headers=H)
    src = _item(r.json(), "coffee")["came_from"]
    assert src["quote"] == "" and src["kept"] is True and src["channel"] == "chat" and src["day"]
    assert "migraine" not in r.text.lower()


def test_a_clean_excerpt_is_still_quoted(svc):
    """The check must not blank ordinary quotes (guards an over-broad fix)."""
    put(svc, LIKE, source_excerpt=LIKE_SAID)
    src = _item(as_member().get("/api/memories/mine", headers=H).json(), "coffee")["came_from"]
    assert "dark roast" in src["quote"]


def _count_reads(svc, monkeypatch):
    calls = {"get": 0, "list": 0, "statuses": []}
    real_get, real_list = svc.get, svc.list_by_status

    async def get(*a, **k):
        calls["get"] += 1
        return await real_get(*a, **k)

    async def lst(*a, **k):
        calls["list"] += 1
        calls["statuses"].append(k.get("status"))
        return await real_list(*a, **k)

    monkeypatch.setattr(svc, "get", get)
    monkeypatch.setattr(svc, "list_by_status", lst)
    return calls


def test_let_go_makes_no_per_row_store_reads(svc, monkeypatch):
    """Many retired rows whose successors are absent from the store: no ``svc.get`` at all, none shown. Live-successor rows are
    still shown. Control: restore ``svc.get(nxt)`` in ``_head_is_live`` -> ``calls['get']`` is 30, red."""
    put(svc, LIKE)
    live = row_id(svc, ME, "coffee")
    for i in range(30):
        put(svc, f"I keep spare kite number {i} in the shed.")
        _retire(svc, f"kite number {i} ", status="superseded", superseded_by_id=f"gone-{i}")
    put(svc, SHED)
    _retire(svc, "bike", status="superseded", superseded_by_id=live)
    calls = _count_reads(svc, monkeypatch)
    data = as_member().get("/api/memories/mine", headers=H).json()
    assert calls["get"] == 0
    texts = [r["text"] for r in data["let_go"]]
    assert any("bike" in t for t in texts) and not any("kite" in t for t in texts)


def test_let_go_reads_the_store_exactly_three_times(svc, monkeypatch):
    """The Let go scan is THREE list reads however many rows there are: one per retired status (superseded, archived) and one
    for the live successors (approved). No fourth list read, no ``svc.get``. Control: add "rejected" to the statuses read in
    ``read_let_go`` -> four reads, red."""
    put(svc, LIKE)
    live = row_id(svc, ME, "coffee")
    for i in range(12):
        put(svc, f"I keep spare kite number {i} in the shed.")
        _retire(svc, f"kite number {i} ", status="superseded", superseded_by_id=live)
    calls = _count_reads(svc, monkeypatch)
    rows = run(memory_space.read_let_go(ME, svc=svc))
    assert len(rows) == 12
    assert sorted(calls["statuses"]) == ["approved", "archived", "superseded"] and calls["list"] == 3
    assert calls["get"] == 0
