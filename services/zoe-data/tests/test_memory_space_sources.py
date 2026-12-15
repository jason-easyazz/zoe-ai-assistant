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

import memory_actor
import memory_authority as auth
import memory_service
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


# ── forget takes every version (forgotten means forever) ───────────────────────────────────────

def _forget_env(monkeypatch):
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "1")


def _status(svc, rid):
    row = svc._col.rows.get(rid)
    return row[1].get("status") if row else None


def _correct(c, rid, text):
    r = c.post(f"/api/memories/mine/{rid}/correct", json={"text": text}, headers=H)
    assert r.status_code == 200, r.text


TEA_1 = "I drink milky tea every afternoon."
TEA_2 = "I drink green tea every afternoon."
TEA_3 = "I drink mint tea every afternoon."


def test_correct_then_forget_takes_the_earlier_version(svc, monkeypatch):
    """The REAL routes: correct a fact, forget the corrected one -> the old value is rejected and never 'let go'.
    Control run: the ``_reject_versions`` call in ``forget_row`` removed -> red (the old value stayed superseded and showed)."""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    old = row_id(svc, ME, "milky")
    c = as_member()
    _correct(c, old, TEA_2)
    new = row_id(svc, ME, "green")
    assert _status(svc, old) == "superseded"
    assert "milky" in c.get("/api/memories/mine", headers=H).text, "before the forget the old value is let go"
    r = c.post(f"/api/memories/mine/{new}/forget", headers=H)
    assert r.status_code == 200, r.text
    assert _status(svc, new) == "rejected" and _status(svc, old) == "rejected"
    body = c.get("/api/memories/mine", headers=H).text
    assert "milky" not in body and "green tea" not in body


def test_an_earlier_version_that_is_no_twin_is_rejected_through_the_real_store_saying_who_acts(svc, monkeypatch):
    """A version from ANOTHER saved turn is no twin (the twin rule needs one turn), so it is taken by the history walk alone and
    rejected by ``_reject_versions``. (A missing ``acting=`` is NOT caught here: ``tests/conftest.py`` fills it in for any test that
    calls the service, so the guard is the static ``test_memory_one_writer``: control run, ``acting=acting`` removed from
    ``_reject_versions``'s review and from the replay's reject -> its call-site test went red.)"""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    old = row_id(svc, ME, "milky")
    c = as_member()
    _correct(c, old, TEA_2)
    new = row_id(svc, ME, "green")
    _set_meta(svc, old, user_turn_id="demo-turn-old")
    _set_meta(svc, new, user_turn_id="demo-turn-new")
    assert c.post(f"/api/memories/mine/{new}/forget", headers=H).status_code == 200
    assert _status(svc, new) == "rejected" and _status(svc, old) == "rejected"


def test_forgetting_by_an_old_id_after_a_correction_takes_the_whole_history(svc, monkeypatch):
    """Greptile P1 on #2766: the page was loaded, then a correction retired the row; "Forget" on the OLD id used to answer 404 and
    leave the current fact. Now a superseded or archived own row is a target like any other (same ownership and protection walls),
    and the walk takes the successor too. Control run: ``RETIRED_STATUSES`` removed from the status check in ``forget_row`` -> red."""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    old = row_id(svc, ME, "milky")
    c = as_member()
    _correct(c, old, TEA_2)
    new = row_id(svc, ME, "green")
    assert _status(svc, old) == "superseded" and _status(svc, new) == "approved"
    r = c.post(f"/api/memories/mine/{old}/forget", headers=H)
    assert r.status_code == 200, r.text
    assert _status(svc, old) == "rejected" and _status(svc, new) == "rejected"
    body = c.get("/api/memories/mine", headers=H).text
    assert "milky" not in body and "green tea" not in body
    assert c.post(f"/api/memories/mine/{old}/forget", headers=H).status_code == 404, "a second forget is the one 'gone' answer"


def test_an_archived_old_id_is_forgotten_and_another_members_retired_row_is_not(svc, monkeypatch):
    """An archived own row forgets like a superseded one; someone else's retired row stays the one 404 (no oracle)."""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    mine = row_id(svc, ME, "milky")
    _set_meta(svc, mine, status="archived")
    c = as_member()
    assert c.post(f"/api/memories/mine/{mine}/forget", headers=H).status_code == 200
    assert _status(svc, mine) == "rejected"
    put(svc, SHED, user=OTHER)
    theirs = row_id(svc, OTHER, "bike")
    _set_meta(svc, theirs, status="superseded")
    assert c.post(f"/api/memories/mine/{theirs}/forget", headers=H).status_code == 404
    assert _status(svc, theirs) == "superseded"


def test_two_corrections_then_forget_the_newest_takes_the_whole_chain(svc, monkeypatch):
    """Correct twice, forget the newest: both earlier versions go. Control run: ``chain_of`` walking ONE step only
    (``frontier = []`` after the first pass) -> red (the first version stayed)."""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    v1 = row_id(svc, ME, "milky")
    c = as_member()
    _correct(c, v1, TEA_2)
    v2 = row_id(svc, ME, "green")
    _correct(c, v2, TEA_3)
    v3 = row_id(svc, ME, "mint")
    assert c.post(f"/api/memories/mine/{v3}/forget", headers=H).status_code == 200
    assert [_status(svc, v) for v in (v1, v2, v3)] == ["rejected"] * 3
    body = c.get("/api/memories/mine", headers=H).text
    for word in ("milky", "green tea", "mint"):
        assert word not in body


def test_the_chain_never_reaches_another_members_row(svc, monkeypatch):
    """A row of OTHER's that claims to be superseded by mine is not mine to forget. Control run: the ``_owns`` check in
    ``chain_of`` removed -> red (OTHER's row was rejected)."""
    _forget_env(monkeypatch)
    put(svc, TEA_1)
    put(svc, "My neighbour keeps a parrot called Biscuit.", user=OTHER)
    mine, theirs = row_id(svc, ME, "milky"), row_id(svc, OTHER, "Biscuit")
    _set_meta(svc, theirs, status="superseded", superseded_by_id=mine, wing=ME)
    assert as_member().post(f"/api/memories/mine/{mine}/forget", headers=H).status_code == 200
    assert _status(svc, theirs) == "superseded"


def test_every_version_is_parked_before_the_first_reject(svc, monkeypatch):
    """The replay of an interrupted forget: the earlier versions' row ids and words are in the PARK-FIRST plan
    (``os_shadow.plan_erase`` via ``pa._plan_forget``), so the shadow replay (``memory_service.erase_rows`` for rows,
    ``exact_words.finish_parked`` for words) finishes them even if the forget stops after it started. Rejecting the versions is a
    status write like the twin rejects, not a new eraser. Control run: ``*(c.id for c in chain)`` removed from ``forget_row``'s
    plan call -> red."""
    import provenance_answers as pa

    _forget_env(monkeypatch)
    put(svc, TEA_1)
    old = row_id(svc, ME, "milky")
    c = as_member()
    _correct(c, old, TEA_2)
    new = row_id(svc, ME, "green")
    seen = {}
    real = pa._plan_forget

    async def spy(user_id, row_ids, exp, *extra, **kw):
        seen["rows"], seen["words"] = list(row_ids), list(extra)
        return await real(user_id, row_ids, exp, *extra, **kw)

    monkeypatch.setattr(pa, "_plan_forget", spy)
    assert c.post(f"/api/memories/mine/{new}/forget", headers=H).status_code == 200
    assert new in seen["rows"] and old in seen["rows"]
    assert any("milky" in w for w in seen["words"])


# ── the forget's history walk is COMPLETE or nothing changes ───────────────────────────────────

def _clone(svc, src, new_id, **kw):
    """A row with ``src``'s owner metadata under ``new_id`` (written straight to the fake store: no ingest, no dedup)."""
    text, meta = svc._col.rows[src]
    svc._col.rows[new_id] = (f"{text} ({new_id})", {**meta, **kw})


def _versions(svc, n):
    """A head (approved) and ``n`` earlier versions linked both ways (v0 oldest). Returns (head id, [earlier ids])."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    ids = [f"demo-ver-{i:03d}" for i in range(n)]
    for i, vid in enumerate(ids):
        succ = ids[i + 1] if i + 1 < n else head
        _clone(svc, head, vid, status="superseded", superseded_by_id=succ,
               supersedes_id=ids[i - 1] if i else "", added_at=f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z")
    _set_meta(svc, head, supersedes_id=ids[-1])
    return head, ids


def _forgetters():
    return [
        pytest.param(lambda svc, rid: memory_space.forget_row(ME, rid, svc=svc), id="member"),
        pytest.param(lambda svc, rid: memory_space.guardian_forget(ME, rid, actor="demo_bar_admin0001", svc=svc), id="guardian"),
    ]


@pytest.mark.parametrize("forget", _forgetters())
def test_a_history_deeper_than_64_is_taken_whole(svc, forget):
    """70 versions of one fact: every one is rejected. Control: the old walk bound (``while frontier and len(seen) <= 64``) put
    back in ``chain_of`` -> red (the oldest versions stayed superseded while the forget answered "forgotten")."""
    head, ids = _versions(svc, 70)
    assert run(forget(svc, head)) == "forgotten"
    assert [_status(svc, v) for v in [head, *ids]] == ["rejected"] * 71


@pytest.mark.parametrize("forget", _forgetters())
def test_an_old_duplicate_past_the_newest_1000_retired_rows_is_found(svc, forget):
    """An archived duplicate of the fact, OLDER than 1,001 unrelated retired rows (so not in a newest-1000 page), pointing at the
    head only by ``duplicate_of``: it is rejected too. Control: ``chain_of`` listing with ``list_by_status(limit=pa.SCAN_LIMIT)``
    instead of ``list_all_rows_strict`` -> red (the duplicate stayed archived)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    for i in range(1001):
        _clone(svc, head, f"demo-noise-{i:04d}", status="archived", duplicate_of=f"demo-elsewhere-{i:04d}",
               added_at=f"2026-09-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z")
    _clone(svc, head, "demo-old-dup", status="archived", duplicate_of=head, added_at="2020-01-01T00:00:00Z")
    assert run(forget(svc, head)) == "forgotten"
    assert _status(svc, "demo-old-dup") == "rejected" and _status(svc, head) == "rejected"
    assert _status(svc, "demo-noise-0000") == "archived", "an unrelated row is never taken"


@pytest.mark.parametrize("forget", _forgetters())
@pytest.mark.parametrize("status", [None, "", "quarantined"])
def test_an_earlier_version_with_a_missing_or_unexpected_status_is_taken(svc, forget, status):
    """Review 2026-12-06: the history was listed per known status, so an earlier version whose status is missing, empty or one
    no list names was never in the index and stayed readable after "forgotten". The index is now the member's rows whatever
    their status. Control: ``_index_rows`` skipping rows whose status is not a known one -> red (the version keeps its status)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-odd-status", superseded_by_id=head)
    text, meta = svc._col.rows["demo-odd-status"]
    if status is None:
        meta.pop("status", None)
    else:
        meta["status"] = status
    svc._col.rows["demo-odd-status"] = (text, meta)
    assert run(forget(svc, head)) == "forgotten"
    assert _status(svc, head) == "rejected" and _status(svc, "demo-odd-status") == "rejected"


def test_a_cycle_in_the_history_ends_and_takes_every_row(svc):
    """Two retired versions pointing at each other (a corrupt store): the walk ends (no row is visited twice) and both go.
    Control: the ``o.id not in seen`` check removed from ``chain_of`` -> the test hangs / red."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-cyc-a", status="superseded", superseded_by_id="demo-cyc-b", supersedes_id="demo-cyc-b")
    _clone(svc, head, "demo-cyc-b", status="superseded", superseded_by_id="demo-cyc-a", supersedes_id="demo-cyc-a")
    _set_meta(svc, head, supersedes_id="demo-cyc-a")
    assert run(memory_space.forget_row(ME, head, svc=svc)) == "forgotten"
    assert [_status(svc, r) for r in (head, "demo-cyc-a", "demo-cyc-b")] == ["rejected"] * 3


def _break_listing(svc, monkeypatch, how):
    if how == "listing_fails":
        async def down(**_kw):
            raise memory_service.MemoryServiceError("store down")
        monkeypatch.setattr(svc, "list_all_rows_strict", down)
    elif how == "no_full_listing":
        monkeypatch.setattr(svc, "list_all_rows_strict", None)
    elif how == "version_read_fails":
        real = svc.get

        async def flaky(mid, **kw):
            if str(mid).startswith("demo-ver-"):
                raise memory_service.MemoryServiceError("store down")
            return await real(mid, **kw)
        monkeypatch.setattr(svc, "get", flaky)
    else:
        monkeypatch.setattr(memory_space, "CHAIN_WALK_LIMIT", 2)


@pytest.mark.parametrize("how", ["listing_fails", "no_full_listing", "version_read_fails", "limit_hit"])
def test_an_incomplete_history_walk_changes_nothing_and_says_so(svc, monkeypatch, how):
    """The member's screen forget, when the whole history cannot be read: 503 with the plain reason, and NOTHING changed - no
    row rejected, no shadow forget, no words erased. Controls: the ``len(seen) > CHAIN_WALK_LIMIT`` raise replaced by ``break``
    -> limit_hit red (a partial forget answered 200); the listing ``except`` in ``chain_of`` returning ``[]`` -> listing_fails red;
    ``chain_of`` called after ``os_shadow.forget_for_erase`` again -> every case red (the shadow forget ran)."""
    import os_shadow
    import provenance_answers as pa
    from routers import memories

    _forget_env(monkeypatch)
    head, ids = _versions(svc, 3)
    calls = []

    async def spy(*_a, **_k):
        calls.append("change")
        return 0
    monkeypatch.setattr(os_shadow, "forget_for_erase", spy)
    monkeypatch.setattr(pa, "_erase_history_words", spy)        # the screen / guardian forget's words step
    real_review = svc.review

    async def review_spy(*a, **k):
        calls.append("review")
        return await real_review(*a, **k)
    monkeypatch.setattr(svc, "review", review_spy)
    _break_listing(svc, monkeypatch, how)
    r = as_member().post(f"/api/memories/mine/{head}/forget", headers=H)
    assert r.status_code == 503 and r.json()["detail"] == memories.CHAIN_UNREAD_DETAIL
    assert calls == []
    assert _status(svc, head) == "approved" and [_status(svc, v) for v in ids] == ["superseded"] * 3


@pytest.mark.parametrize("how", ["listing_fails", "limit_hit"])
def test_a_guardians_forget_on_an_incomplete_history_changes_nothing(svc, monkeypatch, how):
    """The guardian path raises ``ChainIncomplete`` before any change. Control: ``chain_of`` moved back after
    ``os_shadow.forget_for_erase`` / the limit raise replaced by ``break`` -> red."""
    import os_shadow

    head, ids = _versions(svc, 3)
    calls = []

    async def spy(*_a, **_k):
        calls.append("change")
        return 0
    monkeypatch.setattr(os_shadow, "forget_for_erase", spy)
    _break_listing(svc, monkeypatch, how)
    with pytest.raises(memory_space.ChainIncomplete):
        run(memory_space.guardian_forget(ME, head, actor="demo_bar_admin0001", svc=svc))
    assert calls == []
    assert _status(svc, head) == "approved" and [_status(svc, v) for v in ids] == ["superseded"] * 3


def _spy_changes(svc, monkeypatch):
    import os_shadow
    import provenance_answers as pa

    calls = []

    async def spy(*_a, **_k):
        calls.append("change")
        return 0
    monkeypatch.setattr(os_shadow, "forget_for_erase", spy)
    monkeypatch.setattr(pa, "_erase_history_words", spy)        # the screen / guardian forget's words step
    real_review = svc.review

    async def review_spy(*a, **k):
        calls.append("review")
        return await real_review(*a, **k)
    monkeypatch.setattr(svc, "review", review_spy)
    return calls


def test_a_failed_strict_version_read_mid_walk_changes_nothing_and_is_the_plain_503(svc, monkeypatch):
    """An earlier version reachable ONLY by its id (``supersedes_id``; no back link the retired listing would find) whose read
    FAILS in the store: the walk's strict read raises, so the forget answers the plain 503 and nothing changed. A plain ``get``
    would answer None for the failure and the forget would go on and say "forgotten" while that version stayed.
    Control run: ``strict=True`` dropped from the ``svc.get`` in ``memory_space._walk`` -> red (200, the version stayed
    superseded)."""
    from routers import memories

    _forget_env(monkeypatch)
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-only-by-id", status="superseded", superseded_by_id="")
    _set_meta(svc, head, supersedes_id="demo-only-by-id")
    real_sync = svc._get_sync

    def failing(mid):
        if mid == "demo-only-by-id":
            raise RuntimeError("store down")
        return real_sync(mid)
    monkeypatch.setattr(svc, "_get_sync", failing)
    calls = _spy_changes(svc, monkeypatch)
    r = as_member().post(f"/api/memories/mine/{head}/forget", headers=H)
    assert r.status_code == 503 and r.json()["detail"] == memories.CHAIN_UNREAD_DETAIL
    assert calls == []
    assert _status(svc, head) == "approved" and _status(svc, "demo-only-by-id") == "superseded"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_twins_own_earlier_versions_are_all_forgotten(svc, monkeypatch, forget):
    """A twin of the row (one utterance left two) that has its OWN history: an earlier version linked both ways, one reachable
    only by the twin's ``supersedes_id``, and an archived duplicate of the twin. Every one is rejected, in both paths.
    Control run: the ``await _walk(user_id, found, ...)`` call in ``memory_space.history_of`` removed -> red for both
    forgetters (the twin's versions stayed superseded / archived while the forget answered "forgotten")."""
    import provenance_answers as pa

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-twin", supersedes_id="demo-twin-v1")
    _clone(svc, head, "demo-twin-v0", status="superseded", superseded_by_id="demo-twin-v1")
    _clone(svc, head, "demo-twin-v1", status="superseded", superseded_by_id="demo-twin", supersedes_id="demo-twin-v0")
    _clone(svc, head, "demo-twin-v-only-by-id", status="superseded", superseded_by_id="")
    _set_meta(svc, "demo-twin-v0", supersedes_id="demo-twin-v-only-by-id")
    _clone(svc, head, "demo-twin-dup", status="archived", duplicate_of="demo-twin")
    _clone(svc, head, "demo-unrelated", status="superseded", superseded_by_id="demo-elsewhere")

    async def twins(_uid, ref, svc=None, **_kw):
        return [await svc.get("demo-twin")] if ref.id == head else []
    monkeypatch.setattr(pa, "twins_of", twins)
    assert run(forget(svc, head)) == "forgotten"
    took = [head, "demo-twin", "demo-twin-v0", "demo-twin-v1", "demo-twin-v-only-by-id", "demo-twin-dup"]
    assert [_status(svc, r) for r in took] == ["rejected"] * len(took)
    assert _status(svc, "demo-unrelated") == "superseded", "an unrelated row is never taken"


# ── every row taken, its words too; the target read is strict ──────────────────────────────────

ADMIN_USER = {"user_id": "demo_bar_admin0001", "role": "admin", "username": "demo-admin"}


class _Transcript:
    """A stand-in for the saved ``chat_messages`` turns behind ``exact_words``'s three SQL seams (by words, by id, the write)."""

    def __init__(self):
        self.rows = {}

    async def candidates(self, _user_id, needle):
        return [(rid, c, m) for rid, (c, m) in self.rows.items() if needle in c.lower()]

    async def by_id(self, _user_id, ids):
        return [(rid, self.rows[rid][0], self.rows[rid][1]) for rid in ids if rid in self.rows]

    async def setmeta(self, rid, meta):
        self.rows[rid][1] = meta


@pytest.fixture
def words(monkeypatch):
    """The exact-words index (the in-process backend conftest installs) and a fake saved transcript, both observable."""
    import exact_words as xw

    t = _Transcript()
    monkeypatch.setattr(xw, "_transcript_candidates", t.candidates)
    monkeypatch.setattr(xw, "_transcript_rows", t.by_id)                 # a parked words erase finishes its saved turns by id
    monkeypatch.setattr(xw, "_set_transcript_metadata", t.setmeta)
    monkeypatch.setattr(xw, "SqlBackend", type(xw.get_backend()))      # the in-process index stands in for the SQL one
    return t


def _said(svc, words, rid, text, n, **meta):
    """Row ``rid`` (cloned from the owner's head row) with its OWN turn id and excerpt, and those words saved in the exact-words
    index and the transcript - so a forget that skips this row's words leaves them readable."""
    import exact_words as xw

    turn, said = f"demo-turn-{n}", f"honestly {text.lower().rstrip('.')} for sure"
    if rid in svc._col.rows:
        _set_meta(svc, rid, user_turn_id=turn, source_excerpt=said, **meta)
    else:
        _, base = svc._col.rows[next(iter(svc._col.rows))]
        # the owner fields only: a history link copied from the head would tie the row in by a path the test did not draw
        base = {k: v for k, v in base.items() if k not in memory_space.HISTORY_LINKS}
        svc._col.rows[rid] = (text, {**base, "user_turn_id": turn, "source_excerpt": said, **meta})
    run(xw.get_backend().add(ME, turn, 1_790_000_000.0 + n, said, xw.tokens_column(said), "chat"))
    words.rows[f"demo-msg-{n}"] = [said, None]


def _nothing_readable(svc, words, ids):
    """No row of ``ids`` is anything but rejected, no saved turn of the owner is left in the index, every saved transcript turn
    is off the record."""
    import exact_words as xw
    from memory_provenance import OFF_RECORD_JSON_MARK

    assert {rid: _status(svc, rid) for rid in ids} == {rid: "rejected" for rid in ids}
    assert run(xw.get_backend().count(ME)) == 0, "a row's own words are still in the exact-words index"
    assert all(OFF_RECORD_JSON_MARK in str(m or "") for _c, m in words.rows.values()), "a saved turn is still on the record"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_forward_duplicate_reached_through_a_version_is_taken_with_its_history(svc, words, forget):
    """The history is ONE graph: the head's earlier version (reached by ``supersedes_id``) is an archived duplicate of another
    row (``duplicate_of`` FORWARD), and that row has its own earlier version, linked only forward from it. All four go, words
    and all, in both paths. Control run: ``"duplicate_of"`` removed from ``memory_space.HISTORY_LINKS`` -> red for both
    forgetters (the duplicated row and its version stayed readable)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _said(svc, words, head, TEA_1, 1, supersedes_id="demo-g-ver")
    _said(svc, words, "demo-g-ver", "I drink sweet chai every afternoon.", 2, status="archived", duplicate_of="demo-g-dup",
          superseded_by_id="")
    _said(svc, words, "demo-g-dup", "I drink spiced chai every afternoon.", 3, status="approved",
          supersedes_id="demo-g-dup-v0")
    _said(svc, words, "demo-g-dup-v0", "I drink cardamom chai every afternoon.", 4, status="superseded", superseded_by_id="")
    assert run(forget(svc, head)) == "forgotten"
    _nothing_readable(svc, words, [head, "demo-g-ver", "demo-g-dup", "demo-g-dup-v0"])


@pytest.mark.parametrize("forget", _forgetters())
def test_a_twins_own_words_are_erased_too(svc, words, monkeypatch, forget):
    """A twin of the row with its OWN turn id and excerpt (and its own earlier version): rejected AND its words gone from the
    exact-words index and the transcript, in both paths. Control run: the words loop in ``forget_row`` / ``guardian_forget``
    put back to ``for c in chain:`` -> red for the matching forgetter (the twin's turn stayed in the index and on the record)."""
    import provenance_answers as pa

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _said(svc, words, head, TEA_1, 1)
    _said(svc, words, "demo-tw", "I have milky tea each afternoon.", 2, status="approved", supersedes_id="demo-tw-v0")
    _said(svc, words, "demo-tw-v0", "I have builder's tea each afternoon.", 3, status="superseded", superseded_by_id="demo-tw")

    async def twins(_uid, ref, svc=None, **_kw):
        return [await svc.get("demo-tw")] if ref.id == head else []
    monkeypatch.setattr(pa, "twins_of", twins)
    assert run(forget(svc, head)) == "forgotten"
    _nothing_readable(svc, words, [head, "demo-tw", "demo-tw-v0"])


def _target_read_fails(svc, monkeypatch, rid):
    real_sync = svc._get_sync

    def failing(mid):
        if mid == rid:
            raise RuntimeError("store down")
        return real_sync(mid)
    monkeypatch.setattr(svc, "_get_sync", failing)


@pytest.mark.parametrize("path", ["member", "guardian"])
def test_a_failed_read_of_the_target_is_the_plain_503_and_changes_nothing(svc, monkeypatch, path):
    """The row asked for cannot be read: the plain 503 (never 404 / "gone", which would say it was forgotten while it is still
    there), and nothing changed. Member: ``POST /api/memories/mine/{id}/forget``; guardian: an admin's reject through
    ``POST /api/memories/{id}/review``, and ``guardian_forget`` itself raises ``ChainIncomplete``. Controls run: ``_read_target``
    reading with a plain ``svc.get(rid)`` -> member red (404) and the direct guardian call red (no raise); the review route's
    ``strict=True`` dropped -> guardian route red (404)."""
    from test_memory_space import make_client

    _forget_env(monkeypatch)
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    calls = _spy_changes(svc, monkeypatch)
    _target_read_fails(svc, monkeypatch, head)
    if path == "member":
        r = as_member().post(f"/api/memories/mine/{head}/forget", headers=H)
    else:
        r = make_client(lambda _r: dict(ADMIN_USER)).post(f"/api/memories/{head}/review", json={"action": "reject"})
        with pytest.raises(memory_space.ChainIncomplete):
            run(memory_space.guardian_forget(ME, head, actor=ADMIN_USER["user_id"], svc=svc))
    assert r.status_code == 503, r.text
    assert calls == []
    assert _status(svc, head) == "approved"


@pytest.mark.parametrize("forget", _forgetters())
def test_an_expired_archived_duplicate_is_forgotten_too(svc, forget):
    """An archived duplicate of the row whose ``expires_at`` has passed, linked ONLY by ``duplicate_of``: hidden from every read,
    still the member's words, so the forget takes it (both paths). Control run: ``include_expired=True`` dropped from the listing
    call in ``memory_space._retired_index`` -> red for both forgetters (the expired duplicate stayed archived)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-expired-dup", status="archived", duplicate_of=head, expires_at="2020-01-01T00:00:00+00:00")
    assert run(forget(svc, head)) == "forgotten"
    assert _status(svc, "demo-expired-dup") == "rejected" and _status(svc, head) == "rejected"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_crash_in_a_versions_words_step_is_finished_by_the_replay_from_the_parked_turn_id(svc, words, monkeypatch, forget):
    """Physical erase on, a durable plan parked. The forget stops IN an earlier version's words step - which now runs BEFORE any
    history row is erased - so every row is still in the store (rejected) and that version's words are still readable. The
    version's saved turn is worded unlike its quote and text, so only its turn id leads to it; the PARKED plan holds that id.
    The replay of the parked plan (``turn_forget.finish_parked``) then leaves that turn off the index and the record
    even though this process never finished the step. (The state "row erased, words still there" can no longer arise from this
    forget: the rows go after every version's words.) Control run: ``_chain_turns`` returning ``[]`` (only the target's turn id
    parked) -> red for both forgetters (the version's turn stayed in the index and on the record)."""
    import exact_words as xw
    import os_shadow
    import provenance_answers as pa
    import turn_forget
    from memory_provenance import OFF_RECORD_JSON_MARK

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")

    async def scrubbed(_needles):
        return {}
    # the REAL erase_rows over the stand-in store: WHICH rows go is what this test reads. The audit collection and the byte scrub
    # need the real store library (absent from this lane) and are test_memory_physical_erase's.
    monkeypatch.setattr(svc, "_physical_erase", scrubbed)
    monkeypatch.setattr(svc, "_append_audit_sync", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_delete_audit_for_rows_sync", lambda *a, **k: 0)
    monkeypatch.setattr(svc, "_delete_ids", lambda ids: [svc._col.rows.pop(i, None) for i in ids])   # the stand-in has no delete
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _said(svc, words, head, TEA_1, 1, supersedes_id="demo-crash-ver")
    _clone(svc, head, "demo-crash-ver", status="superseded", superseded_by_id=head, supersedes_id="",
           user_turn_id="demo-turn-crash", source_excerpt="I drink rooibos tea daily")
    turn_text = "um so yeah rooibos is what I have most days honestly"
    run(xw.get_backend().add(ME, "demo-turn-crash", 1_790_000_100.0, turn_text, xw.tokens_column(turn_text), "chat"))
    words.rows["demo-msg-crash"] = [turn_text, None]
    parked = []
    real_plan = os_shadow.plan_erase

    async def plan(user_id, *, rows=(), words=None):
        if rows:                                    # the forget's own plan (the words erasers park theirs with no rows)
            parked.append({"rows": list(rows), **((await words()) if words else {})})
        return os_shadow.Plan(user_id, None)
    monkeypatch.setattr(os_shadow, "plan_erase", plan)
    real_words = pa._erase_history_words                    # the screen / guardian forget's words step, per row

    async def crash(user_id, exp, *extra):
        if exp.row_id == "demo-crash-ver":
            raise RuntimeError("process stopped")
        return await real_words(user_id, exp, *extra)
    monkeypatch.setattr(pa, "_erase_history_words", crash)
    with pytest.raises(RuntimeError):
        run(forget(svc, head))
    assert _status(svc, "demo-crash-ver") is not None, "the version's row is erased only after every version's words"
    assert run(xw.get_backend().get(ME, ["demo-turn-crash"])), "the crash left the version's turn behind"
    monkeypatch.setattr(os_shadow, "plan_erase", real_plan)
    monkeypatch.setattr(pa, "_erase_history_words", real_words)
    assert len(parked) == 1
    run(turn_forget.finish_parked(ME, parked[0]))
    assert run(xw.get_backend().get(ME, ["demo-turn-crash"])) == [], "the replay did not find the version's turn"
    assert OFF_RECORD_JSON_MARK in str(words.rows["demo-msg-crash"][1] or ""), "the version's saved turn is still on the record"

def _erasing_store(svc, monkeypatch):
    """The real erase_rows over the stand-in store (as the crash test above), physical erase on, no audit / byte scrub."""
    import tempfile

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    monkeypatch.setattr(svc, "_data_dir", tempfile.mkdtemp(prefix="zoe-erase-pending-"))     # the pending-ids note lands here

    async def scrubbed(_needles):
        return {}
    monkeypatch.setattr(svc, "_physical_erase", scrubbed)
    monkeypatch.setattr(svc, "_append_audit_sync", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_delete_audit_for_rows_sync", lambda *a, **k: 0)
    monkeypatch.setattr(svc, "_delete_ids", lambda ids: [svc._col.rows.pop(i, None) for i in ids])


@pytest.mark.parametrize("forget", _forgetters())
@pytest.mark.parametrize("stop_at", ["words_1", "words_2", "words_3", "words_4", "first_erase", "target_erase"])
def test_an_interruption_after_each_step_leaves_the_target_so_the_retry_finishes(svc, words, monkeypatch, forget, stop_at):
    """No shadow state. Every version has its OWN indexed turn and transcript line. The forget stops at each step (the k-th words
    erase, the history rows' erase, the target's erase); until the LAST erase the requested row is still in the store (the repeat
    does not answer "gone"), and the repeat leaves no version's words, row or turn behind. Control: rows erased BEFORE the words
    (the previous order) -> the words_* and first_erase cases lose the leads to earlier versions' words (red)."""
    import exact_words as xw
    import provenance_answers as pa
    from memory_provenance import OFF_RECORD_JSON_MARK

    _erasing_store(svc, monkeypatch)
    head, ids = _versions(svc, 3)
    everyone = [head, *ids]
    for n, rid in enumerate(everyone, 1):
        _said(svc, words, rid, f"Tea version number {n} is rooibos", n)
    real_erase, real_words = svc.erase_rows, pa._erase_history_words
    calls = {"erase": 0, "words": 0}

    async def erase(user_id, rows, **kw):
        calls["erase"] += 1
        if stop_at == "target_erase" and calls["erase"] == 2:
            assert list(rows) == [head]          # the target goes alone, last
        if stop_at == "first_erase" and calls["erase"] == 1:
            assert head not in list(rows), "the target was in the first erase"
            raise RuntimeError("stopped before the history rows were erased")
        out = await real_erase(user_id, rows, **kw)
        if stop_at == "target_erase" and calls["erase"] == 2:
            raise RuntimeError("stopped after the target erase")
        return out

    async def words_step(*a, **k):
        calls["words"] += 1
        if stop_at == f"words_{calls['words']}":
            raise RuntimeError("stopped in the words step")
        return await real_words(*a, **k)
    monkeypatch.setattr(svc, "erase_rows", erase)
    monkeypatch.setattr(pa, "_erase_history_words", words_step)
    with pytest.raises(RuntimeError):
        run(forget(svc, head))
    if stop_at != "target_erase":
        assert _status(svc, head) is not None, "the requested row was erased before the rest: a repeat would say gone"
        assert all(_status(svc, v) is not None for v in everyone), "a history row was erased before every version's words"
    monkeypatch.setattr(pa, "_erase_history_words", real_words)
    monkeypatch.setattr(svc, "erase_rows", real_erase)
    run(forget(svc, head))
    assert [_status(svc, v) for v in everyone] == [None] * 4
    for n in range(1, 5):
        assert run(xw.get_backend().get(ME, [f"demo-turn-{n}"])) == [], f"version {n}'s indexed turn is still readable"
        assert OFF_RECORD_JSON_MARK in str(words.rows[f"demo-msg-{n}"][1] or ""), f"version {n}'s saved transcript line is still readable"


@pytest.mark.parametrize("forget", _forgetters())
@pytest.mark.parametrize("fails_at", ["history_scrub", "target_scrub"])
def test_a_failed_scrub_with_no_shadow_plan_is_finished_by_the_repeat(svc, monkeypatch, forget, fails_at):
    """No shadow state, so no durable plan. A scrub that does not confirm leaves residue of rows already deleted; the person's repeat
    must still find a row to erase (the target is kept, or put back as a content-free rejected marker) and scrub again, never answer
    "gone" with residue on disk. Control: no marker / target erased after a failed history scrub -> the repeat finds nothing and the
    residue stays (red)."""
    _erasing_store(svc, monkeypatch)
    state = {"calls": 0, "residue": set(), "fail_on": 1 if fails_at == "history_scrub" else 2, "pending": set()}
    real_erase = svc.erase_rows
    real_delete = svc._delete_ids

    def delete(ids):
        state["pending"].update(ids)
        return real_delete(ids)

    async def scrub(_needles):
        state["calls"] += 1
        if state["calls"] == state["fail_on"] and not state.get("done"):
            state["residue"] |= state["pending"]
            return {"ok": False}
        state["residue"].clear()
        state["pending"].clear()
        return {"ok": True}
    monkeypatch.setattr(svc, "_physical_erase", scrub)
    monkeypatch.setattr(svc, "_delete_ids", delete)
    head, ids = _versions(svc, 2)
    with pytest.raises(RuntimeError):
        run(forget(svc, head))
    assert state["residue"], "precondition: the failed scrub left residue"
    state["done"] = True
    assert run(forget(svc, head)) == "forgotten", "the repeat found nothing to finish"
    assert not state["residue"], state
    assert [_status(svc, v) for v in [head, *ids]] == [None] * 3


@pytest.mark.parametrize("forget", _forgetters())
def test_an_exception_between_the_target_delete_and_its_scrub_leaves_a_lead_for_the_repeat(svc, monkeypatch, forget):
    """No shadow plan. The target's rows are deleted and the scrub then RAISES (a crash / exception, not an unconfirmed answer):
    the content-free marker written BEFORE the delete is the repeat's lead - it scrubs again and the marker goes. Control: the
    marker written only after an unconfirmed result -> the repeat answers "gone" and the residue stays (red)."""
    _erasing_store(svc, monkeypatch)
    state = {"calls": 0, "residue": set(), "pending": set()}
    real_delete = svc._delete_ids

    def delete(ids):
        state["pending"].update(ids)
        return real_delete(ids)

    async def scrub(_needles):
        state["calls"] += 1
        if state["calls"] == 2 and not state.get("done"):
            state["residue"] |= state["pending"]
            raise RuntimeError("the process stopped between the delete and the scrub")
        state["residue"].clear()
        state["pending"].clear()
        return {"ok": True}
    monkeypatch.setattr(svc, "_physical_erase", scrub)
    monkeypatch.setattr(svc, "_delete_ids", delete)
    head, ids = _versions(svc, 2)
    with pytest.raises(Exception):
        run(forget(svc, head))
    assert state["residue"] and _status(svc, head) is None, "precondition: the target is gone with residue"
    state["done"] = True
    assert run(forget(svc, head)) == "forgotten", "the repeat found nothing to finish"
    assert not state["residue"], state
    assert [_status(svc, v) for v in [head, *ids]] == [None] * 3, "a row is left"
    assert run(svc.scrub_pending_ids(ME, head)) == [], "the pending note is left"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_repeat_erases_the_ids_an_earlier_attempt_noted_too(svc, monkeypatch, forget):
    """A history row deleted by an earlier attempt (gone from the store, so the repeat's walk no longer finds it) is still erased -
    its audit trail cleaned - because the repeat unions the noted ids with what it found. Control: only the newly found ids passed
    to erase_rows -> the earlier row's id is missing from the repeat's erase (red)."""
    _erasing_store(svc, monkeypatch)
    head, ids = _versions(svc, 2)
    run(svc.mark_scrub_pending(ME, head, [head, *ids]))
    for rid in ids:                                   # the earlier attempt deleted the history rows, then stopped
        svc._col.rows.pop(rid, None)
    erased = []
    real = svc.erase_rows

    async def spy(user_id, rows, **kw):
        erased.append((list(rows), kw.get("finish_missing")))
        return await real(user_id, rows, **kw)
    monkeypatch.setattr(svc, "erase_rows", spy)
    assert run(forget(svc, head)) == "forgotten"
    assert {i for rows, _fm in erased for i in rows} >= set(ids), erased
    assert all(fm for _rows, fm in erased), "the repeat must run with finish_missing"


@pytest.mark.parametrize("forget", _forgetters())
def test_nothing_is_deleted_when_the_erase_note_cannot_be_kept(svc, monkeypatch, forget):
    """No shadow plan and the pending note cannot be written: the request fails BEFORE any row is deleted."""
    _erasing_store(svc, monkeypatch)

    async def cannot(*_a, **_k):
        return False
    monkeypatch.setattr(svc, "mark_scrub_pending", cannot)
    head, ids = _versions(svc, 2)
    with pytest.raises(RuntimeError):
        run(forget(svc, head))
    assert all(_status(svc, v) is not None for v in [head, *ids]), "a row was deleted with no lead kept"


@pytest.mark.parametrize("forget", _forgetters())
@pytest.mark.parametrize("damage", ["corrupt", "unreadable"])
def test_an_unreadable_erase_note_is_try_again_never_gone(svc, monkeypatch, forget, damage):
    """The target is gone and its erase note is the only lead; the note cannot be read (corrupt, or an I/O / permission error). The
    forget RAISES (the route answers "try again"); it never answers "gone" over residue that is still there, and the note is left
    as it was. Control: ``scrub_pending_ids`` reading any failure as [] -> the repeat answers "gone" (red)."""
    _erasing_store(svc, monkeypatch)
    head, ids = _versions(svc, 1)
    assert run(svc.mark_scrub_pending(ME, head, [head, *ids])) is True
    for rid in (head, *ids):
        svc._col.rows.pop(rid, None)
    note = svc._scrub_pending_file()
    if damage == "corrupt":
        note.write_text("{not json")
    else:
        real = type(note).read_text

        def deny(self, *a, **k):
            if self.name == "scrub-pending.json":
                raise PermissionError("denied")
            return real(self, *a, **k)
        monkeypatch.setattr(type(note), "read_text", deny)
    with pytest.raises(Exception):
        run(forget(svc, head))
    assert note.exists(), "the unreadable note was removed"


def test_a_missing_erase_note_still_reads_as_nothing_pending(svc, monkeypatch):
    _erasing_store(svc, monkeypatch)
    assert run(svc.scrub_pending_ids(ME, "no-such-row")) == []


@pytest.mark.parametrize("forget", _forgetters())
def test_a_physical_scrub_that_did_not_confirm_is_not_forgotten(svc, monkeypatch, forget):
    """erase_rows answering physical.ok == false: the request FAILS (the route says 'try again') and a durable plan stays parked.
    Control: ignoring ``physical.ok`` -> returns 'forgotten' (red)."""
    import os_shadow

    _erasing_store(svc, monkeypatch)
    real_erase = svc.erase_rows

    async def unconfirmed(user_id, rows, **kw):
        out = await real_erase(user_id, rows, **kw)
        return {**out, "physical": {"ok": False}}
    monkeypatch.setattr(svc, "erase_rows", unconfirmed)
    plans = []
    real_note = os_shadow.Plan.note_erase

    def note(self, *, result):
        plans.append(self)
        return real_note(self, result=result)
    monkeypatch.setattr(os_shadow.Plan, "note_erase", note)
    head, _ids = _versions(svc, 2)
    with pytest.raises(RuntimeError, match="did not confirm"):
        run(forget(svc, head))
    assert plans, "the failed scrub was never recorded on the plan"


def test_the_complete_listing_never_fetches_another_members_document():
    """A row whose wing is this member but whose user_id is another's matches the query; its DOCUMENT must never be fetched."""
    fetched = []

    class Col:
        rows = {"mine-1": ("my words", {"user_id": ME, "wing": ME}),
                "theirs-1": ("their private words", {"user_id": OTHER, "wing": ME})}

        def get(self, where=None, ids=None, include=None):
            sel = list(ids) if ids is not None else list(self.rows)
            out = {"ids": sel, "metadatas": [self.rows[i][1] for i in sel]}
            if "documents" in (include or []):
                fetched.extend(sel)
                out["documents"] = [self.rows[i][0] for i in sel]
            return out

    fake = SimpleNamespace(_collection=lambda: Col())
    got = memory_service.MemoryService._list_all_rows_sync(fake, ME, True)
    assert [r.id for r in got] == ["mine-1"]
    assert "theirs-1" not in fetched, fetched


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


# ── twins: the complete lookup; words by the saved turn's id; the replay rejects ───────────────

@pytest.mark.parametrize("forget", _forgetters())
def test_an_old_and_an_expired_twin_are_both_forgotten(svc, forget):
    """Two twins of the row (the same saved turn and quote): one OLDER than 1,001 newer approved rows (so outside a newest-1000
    page) and one whose ``expires_at`` has passed (hidden from every read). Both are found and rejected, in both paths; an
    unrelated row stays. Control run: ``candidates=approved`` dropped from the ``pa.twins_of`` call in
    ``memory_space.history_of`` (back to the newest-1000, unexpired lookup) -> red for both forgetters (both twins stayed)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _set_meta(svc, head, user_turn_id="demo-turn-tw", source_excerpt="honestly I drink milky tea every afternoon",
              added_at="2025-01-01T00:00:00Z")
    _clone(svc, head, "demo-twin-old", added_at="2025-01-01T00:00:01Z")
    _clone(svc, head, "demo-twin-expired", expires_at="2020-01-01T00:00:00+00:00")
    for i in range(1001):
        _clone(svc, head, f"demo-newer-{i:04d}", user_turn_id=f"demo-turn-n{i:04d}", source_excerpt=f"unrelated words {i}",
               added_at=f"2026-09-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z")
    assert run(forget(svc, head)) == "forgotten"
    assert [_status(svc, r) for r in (head, "demo-twin-old", "demo-twin-expired")] == ["rejected"] * 3
    assert _status(svc, "demo-newer-0000") == "approved", "an unrelated row is never taken"


@pytest.mark.parametrize("forget", _forgetters())
def test_an_incomplete_twin_lookup_fails_the_forget_and_changes_nothing(svc, monkeypatch, forget):
    """The twin lookup cannot finish: the forget raises ``ChainIncomplete`` (the plain 503) BEFORE anything changes, in both paths.
    Control run: the ``raise ChainIncomplete`` around ``pa.twins_of`` in ``memory_space.history_of`` replaced by
    ``found_twins = []`` -> red for both forgetters (the forget went on and changed the row)."""
    import provenance_answers as pa

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    calls = _spy_changes(svc, monkeypatch)

    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")
    monkeypatch.setattr(pa, "twins_of", down)
    with pytest.raises(memory_space.ChainIncomplete):
        run(forget(svc, head))
    assert calls == [] and _status(svc, head) == "approved"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_saved_turn_worded_unlike_the_row_has_its_transcript_line_erased_by_id(svc, words, forget):
    """The row's saved turn holds words that differ from both the row's text and its quote: the transcript line is found BY THE
    TURN ID (from the index entry's own words) and taken off the record, and the index entry goes, in both paths.
    Control run: the ``exact_words.finish_parked(user_id, [exp.turn_id], ())`` step removed from ``pa._erase_history_words``
    (leaving only the shared ``pa._erase_words``, main's ``exact_words.erase_turn``) -> red for both forgetters (the transcript
    line stayed on the record)."""
    import exact_words as xw
    from memory_provenance import OFF_RECORD_JSON_MARK

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _set_meta(svc, head, user_turn_id="demo-turn-unlike", source_excerpt="I drink milky tea every afternoon")
    said = "right so in the afternoons it is always the milky one for me"
    run(xw.get_backend().add(ME, "demo-turn-unlike", 1_790_000_200.0, said, xw.tokens_column(said), "chat"))
    words.rows["demo-msg-unlike"] = [said, None]
    assert run(forget(svc, head)) == "forgotten"
    assert run(xw.get_backend().get(ME, ["demo-turn-unlike"])) == []
    assert OFF_RECORD_JSON_MARK in str(words.rows["demo-msg-unlike"][1] or ""), "the saved turn is still on the record"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_crash_with_physical_erase_off_is_finished_by_the_replay_every_row_rejected(svc, monkeypatch, forget):
    """Physical erase OFF; the forget stops after the target's reject, before a twin and an earlier version are rejected (the
    store refuses the twin's reject). The replay of the parked plan (``turn_forget.finish_parked``) rejects EVERY parked row, so
    nothing stays readable. Control run: the reject block in ``turn_forget.finish_parked`` removed -> red for both forgetters
    (the twin and the version stayed approved / superseded)."""
    import os_shadow
    import provenance_answers as pa
    import turn_forget

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _set_meta(svc, head, supersedes_id="demo-off-ver")
    _clone(svc, head, "demo-off-twin", supersedes_id="")
    _clone(svc, head, "demo-off-ver", status="superseded", superseded_by_id=head, supersedes_id="")
    parked = []

    async def plan(user_id, *, rows=(), words=None):
        if rows:
            parked.append({"rows": list(rows), **((await words()) if words else {})})
        return os_shadow.Plan(user_id, None)
    monkeypatch.setattr(os_shadow, "plan_erase", plan)

    async def twins(_uid, ref, svc=None, **_kw):
        return [await svc.get("demo-off-twin")] if ref.id == head else []
    monkeypatch.setattr(pa, "twins_of", twins)
    real_review = svc.review

    async def refusing(mem_id, **kw):
        if mem_id == "demo-off-twin":
            return None                                   # the interrupted forget never got past this row
        return await real_review(mem_id, **kw)
    monkeypatch.setattr(svc, "review", refusing)
    with pytest.raises(RuntimeError):
        run(forget(svc, head))
    assert _status(svc, "demo-off-twin") == "approved" and _status(svc, "demo-off-ver") == "superseded"
    monkeypatch.setattr(svc, "review", real_review)
    monkeypatch.setattr(os_shadow, "plan_erase", plan)
    assert len(parked) == 1
    run(turn_forget.finish_parked(ME, parked[0]))
    assert [_status(svc, r) for r in (head, "demo-off-twin", "demo-off-ver")] == ["rejected"] * 3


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


# ── cross-review round: twins of retired versions; ownership before any read; the twin search is bounded ───────────

@pytest.mark.parametrize("forget", _forgetters())
def test_a_retired_versions_live_twin_is_forgotten_too(svc, forget):
    """An earlier (superseded) version has a LIVE twin from the utterance that made it - a different saved turn from the head's,
    so only the earlier version can reach it. Forgetting the head takes it. Control: the status filter put back on ``todo`` in
    ``memory_space.history_of`` (twins looked up for approved rows only) -> red for both forgetters (the twin stayed approved)."""
    put(svc, TEA_2)
    head = row_id(svc, ME, "green")
    _set_meta(svc, head, user_turn_id="demo-turn-new", source_excerpt="actually I drink green tea every afternoon")
    _clone(svc, head, "demo-old", status="superseded", superseded_by_id=head, user_turn_id="demo-turn-old",
           source_excerpt="honestly I drink milky tea every afternoon", added_at="2025-03-01T00:00:00Z")
    _clone(svc, "demo-old", "demo-old-twin", status="approved", superseded_by_id="", added_at="2025-03-01T00:00:01Z")
    put(svc, SHED)
    assert run(forget(svc, head)) == "forgotten"
    assert [_status(svc, r) for r in (head, "demo-old", "demo-old-twin")] == ["rejected"] * 3
    assert _status(svc, row_id(svc, ME, "bike")) == "approved", "an unrelated row is never taken"


@pytest.mark.parametrize("key", list(memory_space.HISTORY_LINKS))
@pytest.mark.parametrize("forget", _forgetters())
def test_a_link_to_another_members_row_is_never_read(svc, monkeypatch, forget, key):
    """My row names OTHER's row in a history link. The forget finishes and OTHER's row is never LOADED (no ``svc.get`` of its id)
    and never changed. Control: the ``other in own_ids`` check removed from ``memory_space._walk`` -> red (the id was read)."""
    put(svc, TEA_1)
    put(svc, "My neighbour keeps a parrot called Biscuit.", user=OTHER)
    mine, theirs = row_id(svc, ME, "milky"), row_id(svc, OTHER, "Biscuit")
    _set_meta(svc, mine, **{key: theirs})
    read = []
    real_get = svc.get

    async def get(mem_id, *a, **k):
        read.append(mem_id)
        return await real_get(mem_id, *a, **k)
    monkeypatch.setattr(svc, "get", get)
    assert run(forget(svc, mine)) == "forgotten"
    assert theirs not in read
    assert _status(svc, theirs) == "approved" and _status(svc, mine) == "rejected"


@pytest.mark.parametrize("forget", _forgetters())
def test_a_twin_search_past_its_bound_fails_the_forget_and_changes_nothing(svc, monkeypatch, forget):
    """More twin comparisons than ``TWIN_WORK_LIMIT``: ``ChainIncomplete`` (the plain 503) BEFORE anything changes.
    Control: the ``TWIN_WORK_LIMIT`` check removed from ``memory_space.history_of`` -> red (the forget went on)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    calls = _spy_changes(svc, monkeypatch)
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", 0)
    with pytest.raises(memory_space.ChainIncomplete):
        run(forget(svc, head))
    assert calls == [] and _status(svc, head) == "approved"


def test_the_twin_scan_of_a_complete_listing_runs_off_the_event_loop(svc, monkeypatch):
    """With a ``candidates`` listing longer than ``TWIN_INLINE_WORK``, ``pa.twins_of`` hands the scan to a worker thread; a short one
    runs inline (no hop at all). Control: the ``asyncio.to_thread`` call in ``provenance_answers.twins_of`` replaced by a direct
    ``scan(...)`` -> red (no hand-off recorded); the inline branch removed -> the short-listing line goes red."""
    import asyncio
    import provenance_answers as pa

    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    _clone(svc, head, "demo-tw-thread")
    ref, twin = run(svc.get(head)), run(svc.get("demo-tw-thread"))
    handed = []
    real = asyncio.to_thread

    async def spy(fn, *a, **k):
        handed.append(getattr(fn, "__name__", ""))
        return await real(fn, *a, **k)
    monkeypatch.setattr(pa.asyncio, "to_thread", spy)
    got = run(pa.twins_of(ME, ref, svc=svc, strict=True, candidates=[ref, twin]))
    assert [r.id for r in got] == ["demo-tw-thread"] and handed == [], "a short listing is scanned inline: no worker hop"
    monkeypatch.setattr(pa, "TWIN_INLINE_WORK", 1)
    got = run(pa.twins_of(ME, ref, svc=svc, strict=True, candidates=[ref, twin]))
    assert [r.id for r in got] == ["demo-tw-thread"] and handed == ["scan"]


# ── the twin scans of a forget hold the event loop for a BOUNDED amount of work, however long the history or listing ──────────

def _loop_scan_spy(monkeypatch):
    """Count the twin comparisons ``pa.twins_of``'s ``scan`` makes ON the calling (event-loop) thread - one per candidate row, seen
    as the ``_owns`` call ``scan`` makes for it - and every ``asyncio.to_thread`` hand-off."""
    import asyncio
    import sys
    import threading
    import provenance_answers as pa

    me, seen = threading.get_ident(), {"loop": 0, "thread": 0, "handed": 0}
    real_owns, real_to_thread = pa._owns, asyncio.to_thread

    def owns(meta, user_id):
        if sys._getframe(1).f_code.co_name == "scan":
            seen["loop" if threading.get_ident() == me else "thread"] += 1
        return real_owns(meta, user_id)

    async def to_thread(fn, *a, **k):
        seen["handed"] += 1
        return await real_to_thread(fn, *a, **k)
    monkeypatch.setattr(pa, "_owns", owns)
    monkeypatch.setattr(pa.asyncio, "to_thread", to_thread)
    return seen


def _approved_noise(svc, head, n):
    """``n`` more approved rows of the same owner that are nobody's twin (their own turn, quote and words, a year away)."""
    _text, meta = svc._col.rows[head]
    for i in range(n):
        svc._col.rows[f"demo-ap-{i:04d}"] = (f"Stamp album volume {i} sits on the hallway shelf.",
                                             {**meta, "status": "approved", "user_turn_id": f"demo-turn-ap{i:04d}",
                                              "source_excerpt": f"stamp album volume {i}", "added_at": "2024-01-01T00:00:00Z",
                                              "supersedes_id": "", "superseded_by_id": ""})


@pytest.mark.parametrize("forget", _forgetters())
def test_a_long_history_over_a_short_listing_scans_off_the_loop_past_one_shared_allowance(svc, monkeypatch, forget):
    """200 earlier versions over a 10-row approved listing = 201 scans x 10 rows = 2,010 comparisons, each scan small enough to fit
    a per-call bound: the on-loop total must still stay within ONE ``pa.TWIN_INLINE_WORK`` for the whole forget; the rest goes to
    worker threads. Control (next test): an allowance that is not shared / not bounded -> the on-loop count is the full 2,010."""
    import provenance_answers as pa

    head, ids = _versions(svc, 200)
    _approved_noise(svc, head, 9)
    seen = _loop_scan_spy(monkeypatch)
    assert run(forget(svc, head)) == "forgotten"
    assert [_status(svc, v) for v in [head, *ids]] == ["rejected"] * 201
    assert 0 < seen["loop"] <= pa.TWIN_INLINE_WORK, seen
    assert seen["handed"] > 0 and seen["thread"] >= 2009 - pa.TWIN_INLINE_WORK, seen


def test_control_an_unshared_inline_allowance_is_seen_scanning_on_the_loop(svc, monkeypatch):
    """The spy above is not vacuous: the same history with no effective inline bound (``TWIN_INLINE_WORK`` huge - what a per-call
    row bound amounts to when every scan is short) scans all 2,009 comparisons ON the loop (the head never meets itself), and the assertion above would fail."""
    import provenance_answers as pa

    head, ids = _versions(svc, 200)
    _approved_noise(svc, head, 9)
    monkeypatch.setattr(pa, "TWIN_INLINE_WORK", 10 ** 9)
    seen = _loop_scan_spy(monkeypatch)
    assert run(memory_space.forget_row(ME, head, svc=svc)) == "forgotten"
    assert seen["loop"] == 201 * 10 - 1 and seen["thread"] == 0, seen      # (the head's own scan skips the head)


@pytest.mark.parametrize("forget", _forgetters())
def test_a_listing_past_the_inline_allowance_is_never_scanned_on_the_loop(svc, monkeypatch, forget):
    """A forget over an approved listing longer than ``pa.TWIN_INLINE_WORK`` (100 rows): no comparison on the loop, every scan
    handed to a worker thread."""
    import provenance_answers as pa

    head, _ids = _versions(svc, 3)
    _approved_noise(svc, head, 99)
    seen = _loop_scan_spy(monkeypatch)
    assert run(forget(svc, head)) == "forgotten"
    assert seen["loop"] == 0 and seen["handed"] >= 4 and seen["thread"] >= 4 * 99, seen      # the ref itself is never compared
    assert pa.TWIN_INLINE_WORK < 100


def _walk_yield_spy(monkeypatch):
    """Count the ``asyncio.sleep(0)`` hand-backs the history walk makes (memory_space's own asyncio reference)."""
    import asyncio

    seen = {"yields": 0}
    real = asyncio.sleep

    async def sleep(delay, *a, **k):
        if delay == 0:
            seen["yields"] += 1
        return await real(delay, *a, **k)
    monkeypatch.setattr(memory_space.asyncio, "sleep", sleep)
    return seen


def _wide(svc, n):
    """A head and ``n`` rows that each name it as their duplicate (reverse edges only: the walk makes no read for them)."""
    put(svc, TEA_1)
    head = row_id(svc, ME, "milky")
    for i in range(n):
        _clone(svc, head, f"demo-dup-{i:04d}", status="archived", duplicate_of=head)
    return head


@pytest.mark.parametrize("forget", _forgetters())
def test_a_wide_history_walk_gives_the_loop_back_every_so_often(svc, monkeypatch, forget):
    """The reverse-only walk has no read to await: it must hand the loop back every ``WALK_YIELD_EVERY`` rows. Control: with the
    yield removed (``WALK_YIELD_EVERY`` huge) the count is zero and this assertion fails."""
    head = _wide(svc, 400)
    seen = _walk_yield_spy(monkeypatch)
    assert run(forget(svc, head)) == "forgotten"
    assert seen["yields"] >= 400 // memory_space.WALK_YIELD_EVERY, seen


def test_control_without_the_walk_yield_nothing_is_handed_back(svc, monkeypatch):
    head = _wide(svc, 400)
    monkeypatch.setattr(memory_space, "WALK_YIELD_EVERY", 10 ** 9)
    seen = _walk_yield_spy(monkeypatch)
    assert run(memory_space.forget_row(ME, head, svc=svc)) == "forgotten"
    assert seen["yields"] == 0, seen


@pytest.mark.parametrize("forget", _forgetters())
def test_one_row_named_by_more_rows_than_the_bound_is_refused_before_the_walk_visits_any(svc, monkeypatch, forget):
    """The bound is checked on the reverse-edge list BEFORE it is copied or visited: refused, nothing changed, no yield made."""
    head = _wide(svc, 30)
    monkeypatch.setattr(memory_space, "CHAIN_WALK_LIMIT", 10)
    seen = _walk_yield_spy(monkeypatch)
    before = {rid: _status(svc, rid) for rid in svc._col.rows}
    with pytest.raises(memory_space.ChainIncomplete):
        run(forget(svc, head))
    assert {rid: _status(svc, rid) for rid in svc._col.rows} == before
    assert seen["yields"] == 0


@pytest.mark.parametrize("old_status", ["superseded", "archived"])
def test_a_guardian_forget_by_a_retired_id_takes_the_whole_history(svc, old_status):
    """An admin reject of a superseded / archived row of a member is that member's forget of the WHOLE history (was: ordinary
    review of that one row, history intact). Control: ``guardian_forget_open`` without the retired statuses -> 'gone'."""
    head, ids = _versions(svc, 3)
    _set_meta(svc, ids[0], status=old_status)
    assert memory_space.guardian_forget_open(svc._col.rows[ids[0]][1])
    assert run(memory_space.guardian_forget(ME, ids[0], actor="demo_bar_admin0001", svc=svc)) == "forgotten"
    assert [_status(svc, v) for v in [head, *ids]] == ["rejected"] * 4


def test_the_inline_allowance_is_low_milliseconds_of_worst_case_work():
    """The arithmetic behind ``pa.TWIN_INLINE_WORK``, measured: ``TWIN_INLINE_WORK`` worst-case rows (the same saved turn and quote
    and nearly the same words, so every row runs the whole comparison, content words included), scanned on the loop. Best of five
    (scheduler noise is not the scan): well under 25 ms - measured 3.8 ms best-of-five on this Jetson (~60 us a row)."""
    import asyncio
    import time
    import provenance_answers as pa

    words = "honestly I drink milky peppermint tea with honey every single afternoon after the long school run home"
    meta = {"user_id": ME, "user_turn_id": "demo-turn-w", "source_excerpt": words, "added_at": "2026-01-01T00:00:00Z"}
    ref = SimpleNamespace(id="demo-w-ref", text=words, metadata=dict(meta))
    rows = [SimpleNamespace(id=f"demo-w-{i:03d}", text=f"{words} cardamom{i}", metadata=dict(meta)) for i in range(pa.TWIN_INLINE_WORK)]

    async def once():
        t = time.perf_counter()
        got = await pa.twins_of(ME, ref, svc=object(), strict=True, candidates=rows)
        return time.perf_counter() - t, got
    best = None
    for _ in range(5):
        dt, got = asyncio.run(once())
        best = dt if best is None else min(best, dt)
    assert len(got) == pa.TWIN_INLINE_WORK, "every worst-case row is a twin: the whole comparison ran"
    assert best < 0.025, f"{pa.TWIN_INLINE_WORK} worst-case comparisons took {best * 1000:.1f} ms on the loop"


# ── the index of the member's WHOLE listing is built on the loop only within the same allowance (review blocker, #2766) ──────────

def _index_spy(monkeypatch):
    """Count the rows ``memory_space._index_rows`` indexes ON the calling (event-loop) thread vs in a worker thread - one per row
    listed, seen as the ``pa._owns`` call it makes for each."""
    import sys
    import threading
    import provenance_answers as pa

    me, seen = threading.get_ident(), {"loop": 0, "thread": 0}
    real_owns = pa._owns

    def owns(meta, user_id):
        if sys._getframe(1).f_code.co_name == "_index_rows":
            seen["loop" if threading.get_ident() == me else "thread"] += 1
        return real_owns(meta, user_id)
    monkeypatch.setattr(pa, "_owns", owns)
    return seen


def _listing_noise(svc, head, n):
    """``n`` more rows of the same owner in every status, none linked to the head's history (a big store, a tiny history)."""
    _text, meta = svc._col.rows[head]
    statuses = ("approved", "rejected", "superseded", "archived", "pending", "disputed")
    for i in range(n):
        svc._col.rows[f"demo-ls-{i:04d}"] = (f"Seashell jar number {i} sits by the back door.",
                                             {**meta, "status": statuses[i % len(statuses)], "user_turn_id": f"demo-turn-ls{i:04d}",
                                              "source_excerpt": f"seashell jar number {i}", "added_at": "2024-01-01T00:00:00Z",
                                              "supersedes_id": "", "superseded_by_id": "", "duplicate_of": ""})


@pytest.mark.parametrize("forget", _forgetters())
def test_a_big_listing_is_never_indexed_on_the_event_loop(svc, monkeypatch, forget):
    """A tiny history (head + 2 versions) in a big store (600 more rows across every status): the reverse index over the WHOLE
    strict listing is built in a worker thread - not one row of it on the loop - and the forget still takes the whole history and
    nothing else. Control run: ``if rows <= budget[0]:`` in ``memory_space._retired_index`` made ``if True:`` (the index always
    built inline, as the PR had it) -> red for both forgetters (``loop`` == every listed row, ``thread`` == 0)."""
    head, ids = _versions(svc, 2)
    _listing_noise(svc, head, 600)
    seen = _index_spy(monkeypatch)
    assert run(forget(svc, head)) == "forgotten"
    assert [_status(svc, v) for v in [head, *ids]] == ["rejected"] * 3
    assert _status(svc, "demo-ls-0000") == "approved"
    assert seen["loop"] == 0 and seen["thread"] >= 603, seen


def test_a_tiny_store_is_indexed_inline_with_no_worker_hop(svc, monkeypatch):
    """The other side of the same allowance: a store that fits it is indexed ON the loop and the index makes no executor hop
    (``asyncio.to_thread`` is never handed ``_index_rows``) - what keeps the no-shadow-state forget hop-free."""
    import asyncio

    head, ids = _versions(svc, 2)
    seen = _index_spy(monkeypatch)
    handed, real = [], asyncio.to_thread

    async def spy(fn, *a, **k):
        handed.append(getattr(fn, "__name__", ""))
        return await real(fn, *a, **k)
    monkeypatch.setattr(memory_space.asyncio, "to_thread", spy)
    assert run(memory_space.forget_row(ME, head, svc=svc)) == "forgotten"
    assert 0 < seen["loop"] and seen["thread"] == 0 and "_index_rows" not in handed, (seen, handed)
