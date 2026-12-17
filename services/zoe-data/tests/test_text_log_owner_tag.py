"""ZOE_TEXT_LOG_OWNER_TAG: the three local text logs carry who each line belongs to, and a member erase removes only theirs.

Owner direction 2026-12-16 ("tag them, tag everything"), overruling the "a hash cannot be attributed" design: with the flag ``on``
every NEW line of the router shadow log, the intent-miss log and the voice STT log carries an ``owner`` field (a member id,
``@guest`` or ``@unknown``) and ``erase_all_text(user_id)`` drops that member's lines plus every untagged line, keeping everyone
else's. With it ``off`` (default) every write and erase is main's, byte for byte. Throwaway logs only; invented ids.

Negative controls (each was run red, then restored):
  * ``with_owner`` returns ``line`` unchanged                      -> the tag tests fail (no ``owner`` field)
  * ``_strip_or_drop`` ignores ``owner``                           -> the member-erase test fails (B's and guest lines cleared)
  * ``erase_all_text`` passes ``owner`` with the flag off          -> the flag-off erase test fails
"""
from __future__ import annotations

import contextvars
import importlib.util
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

import kernel_door
import local_text_logs as ltl
import named_guests
import recall_gate_trace
import semantic_router as _REAL_SR

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[3]
ANN, BOB = "u-ann", "u-bob"


@pytest.fixture
def logs(tmp_path, monkeypatch):
    """The three logs in a temp dir, the extra reach on (so the STT log is in play), nobody identified by default."""
    paths = {"router": tmp_path / "data" / "router_head_shadow.jsonl", "miss": tmp_path / "misses.jsonl",
             "stt": tmp_path / "voice" / "voice_stt.jsonl"}
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZOE_ROUTER_HEAD_LOG", str(paths["router"]))
    monkeypatch.setenv("ZOE_INTENT_MISS_LOG", str(paths["miss"]))
    monkeypatch.setenv("ZOE_VOICE_STT_LOG", str(paths["stt"]))
    monkeypatch.setenv("ZOE_FORGET_REACH_EXTRA", "on")
    monkeypatch.delenv("ZOE_TELEGRAM_STT_CAPTURE_DIR", raising=False)
    monkeypatch.setenv("ZOE_ADHOC_BACKUP_DIR", str(tmp_path / "adhoc"))
    monkeypatch.delenv("ZOE_TEXT_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.setenv("ZOE_TEXT_LOG_OWNER_TAG", "on")
    monkeypatch.setattr(recall_gate_trace, "erase_all", lambda: 0)
    monkeypatch.setattr(named_guests, "current", lambda: None)
    monkeypatch.setattr(kernel_door, "acting", lambda: None)
    return paths


def _acting(monkeypatch, user_id):
    monkeypatch.setattr(kernel_door, "acting", lambda: (user_id, ()) if user_id is not None else None)


def _guest_bound(monkeypatch):
    monkeypatch.setattr(named_guests, "current", lambda: object())


def rows(path: Path) -> list[dict]:
    assert ltl.drain_held_writes()                     # a resolved voice turn's lines are appended on the held-line writer thread
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def miss(text: str, ts: float = 1.0) -> str:
    return json.dumps({"text": text, "ts": ts, "traffic_class": "household"})


def shadow(utt: str, text: str | None = None, ts: float = 1.0) -> str:
    r = {"ts": ts, "utt": utt, "head_pred": "chat", "head_conf": 0.9, "head_routed": "chat", "actual_routed": "chat", "agree": True,
         "two_stage_domain": "chat", "mode": "shadow2", "traffic": "household"}
    if text is not None:
        r["utt_text"] = text
    return json.dumps(r, sort_keys=True)


def stt(text: str, ts: str | None = None) -> str:
    return json.dumps({"ts": ts or datetime.now(timezone.utc).isoformat(), "route": "transcribe", "panel_id": "p-test",
                       "transcript": text, "transcript_chars": len(text)}, ensure_ascii=False)


# ── writing ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_tag_maps_members_guests_and_nobody_to_distinct_values(logs):
    assert ltl._classify(ANN) == ANN
    assert {ltl._classify(u) for u in ("guest", "voice-guest", "guest-abc")} == {ltl.GUEST_TAG}
    assert {ltl._classify(u) for u in (None, "", "unknown", "voice-daemon", "family-admin", "__household__", "@guest")} == {ltl.UNKNOWN_TAG}
    assert len({ltl.GUEST_TAG, ltl.NAMED_GUEST_TAG, ltl.UNKNOWN_TAG}) == 3 and ltl._classify(ltl.NAMED_GUEST_TAG) == ltl.UNKNOWN_TAG and ltl._classify(ltl.GUEST_TAG) == ltl.UNKNOWN_TAG      # a fixed tag is never a member id


def test_intent_miss_lines_carry_member_guest_and_unknown_tags(logs):
    assert ltl.append_line(ltl.INTENT_MISSES, miss("one"), owner=ANN)
    assert ltl.append_line(ltl.INTENT_MISSES, miss("two"), owner="guest")
    assert ltl.append_line(ltl.INTENT_MISSES, miss("three"), owner="unknown")
    got = rows(logs["miss"])
    assert [r["owner"] for r in got] == [ANN, ltl.GUEST_TAG, ltl.UNKNOWN_TAG]
    assert [r["text"] for r in got] == ["one", "two", "three"] and all(r["traffic_class"] == "household" for r in got)


def test_the_tag_is_added_after_the_existing_fields_without_changing_them(logs):
    line = miss("same bytes")
    ltl.append_line(ltl.INTENT_MISSES, line, owner=BOB)
    written = logs["miss"].read_text().rstrip("\n")
    assert written == line[:-1] + ', "owner": "u-bob"}'


def test_the_turn_speaker_and_a_named_guest_tag_lines_whose_site_has_no_user_id(logs, monkeypatch):
    def turn():
        ltl.note_owner(BOB)                                   # the voice turn identified its speaker after STT
        ltl.append_line(ltl.VOICE_STT, stt("bob speaking"))
    contextvars.copy_context().run(turn)
    _acting(monkeypatch, ANN)                                 # whoever the request acts for, when nothing better is known
    ltl.append_line(ltl.VOICE_STT, stt("ann typing"))
    _guest_bound(monkeypatch)                                 # a named guest's voice wins over any session
    ltl.append_line(ltl.VOICE_STT, stt("guest speaking"), owner=ANN)
    assert [r["owner"] for r in rows(logs["stt"])] == [BOB, ANN, ltl.NAMED_GUEST_TAG]


def test_the_router_shadow_writer_tags_from_the_turn(logs, monkeypatch):
    import semantic_router as sr

    _acting(monkeypatch, ANN)
    assert sr._append_shadow_line(str(logs["router"]), shadow("a" * 12, "lamp on")) is True
    _acting(monkeypatch, "voice-guest")
    assert sr._append_shadow_line(str(logs["router"]), shadow("b" * 12)) is True
    _acting(monkeypatch, None)
    assert sr._append_shadow_line(str(logs["router"]), shadow("c" * 12)) is True
    assert [(r["utt"][0], r["owner"]) for r in rows(logs["router"])] == [("a", ANN), ("b", ltl.GUEST_TAG), ("c", ltl.UNKNOWN_TAG)]


def test_the_intent_router_miss_site_passes_its_user_id(logs):
    import intent_router

    assert intent_router.detect_intent("zorbly quixotic frandle wumple", user_id=ANN) is None
    got = rows(logs["miss"])
    assert got and got[-1]["owner"] == ANN


def test_the_voice_stt_site_tags_its_line(logs):
    from routers import voice_tts

    contextvars.copy_context().run(lambda: (ltl.note_owner(ANN), voice_tts._log_voice_stt_sample(
        route="transcribe", panel_id="p-test", audio_bytes=1, suffix=".wav", transcript="hello")))
    got = rows(logs["stt"])
    assert got[-1]["owner"] == ANN and got[-1]["transcript"] == "hello"


def _script(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod


def test_every_existing_reader_still_parses_tagged_lines(logs, monkeypatch):
    import capability_gap as cg
    import evolution_notice
    import semantic_router as sr

    _acting(monkeypatch, ANN)
    sr._append_shadow_line(str(logs["router"]), shadow("a" * 12, "lamp on", ts=5.0))
    ltl.append_line(ltl.INTENT_MISSES, miss("some miss", ts=5.0), owner=ANN)
    ltl.append_line(ltl.VOICE_STT, stt("a transcript"), owner=ANN)

    assert len(_script("scripts/maintenance/router_shadow_report.py", "_t_rsr").load(str(logs["router"]))) == 1
    assert len(_script("scripts/maintenance/router_shadow2_report.py", "_t_rs2").load(str(logs["router"]))) == 1
    stt_rows = _script("scripts/maintenance/stt_accuracy_report.py", "_t_star").load_stt_rows([logs["stt"]])
    assert [r.text for r in stt_rows] == ["a transcript"]
    assert len(_script("labs/router-selftrain/mine_candidates.py", "_t_mine").load_shadow(str(logs["router"]))) == 1
    assert cg.parse_miss_record(rows(logs["miss"])[0]) is not None
    cg.parse_shadow_record(rows(logs["router"])[0])                                          # parses (an agreeing turn is no event)
    recs, _covers, _trunc = evolution_notice._window_records(ltl.INTENT_MISSES, 0.0, 10.0)
    assert [r["text"] for r in recs] == ["some miss"]
    assert sr.filter_shadow_traffic(rows(logs["router"]), "household") == rows(logs["router"])
    assert ltl.count_text(ltl.ROUTER_SHADOW) == (1, 1) and ltl.count_malformed(ltl.INTENT_MISSES) == 0


# ── the member erase ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _tag(line: str, owner: str) -> str:
    return line[:-1] + f', "owner": "{owner}"}}'


def _seed(paths) -> None:
    """Each log: an UNTAGGED old line, and lines of ann, bob, a generic guest, a named guest and nobody; rotated ``.1`` segments."""
    paths["router"].with_name(paths["router"].name + ".1").write_text("\n".join([
        shadow("0" * 12, "old untagged words"), _tag(shadow("1" * 12, "ann rotated"), ANN), _tag(shadow("2" * 12, "bob rotated"), BOB)]) + "\n")
    paths["router"].write_text("\n".join([
        shadow("3" * 12), _tag(shadow("4" * 12), ANN), _tag(shadow("5" * 12, "bob"), BOB),
        _tag(shadow("6" * 12, "guest"), ltl.GUEST_TAG), _tag(shadow("7" * 12, "nobody"), ltl.UNKNOWN_TAG),
        _tag(shadow("8" * 12, "named"), ltl.NAMED_GUEST_TAG)]) + "\n")
    paths["miss"].write_text("\n".join([
        miss("untagged"), _tag(miss("ann"), ANN), _tag(miss("bob"), BOB), _tag(miss("guest"), ltl.GUEST_TAG),
        _tag(miss("nobody"), ltl.UNKNOWN_TAG), _tag(miss("named"), ltl.NAMED_GUEST_TAG)]) + "\n")
    paths["stt"].with_name(paths["stt"].name + ".1").write_text("\n".join([stt("untagged rotated"), _tag(stt("ann rotated"), ANN)]) + "\n")
    paths["stt"].write_text("\n".join([_tag(stt("bob"), BOB), _tag(stt("ann"), ANN), _tag(stt("guest"), ltl.GUEST_TAG),
                                       _tag(stt("nobody"), ltl.UNKNOWN_TAG), _tag(stt("named"), ltl.NAMED_GUEST_TAG)]) + "\n")


def test_a_member_erase_removes_theirs_and_every_cannot_tell_line_and_keeps_the_rest(logs):
    _seed(logs)
    router1 = logs["router"].with_name(logs["router"].name + ".1")
    stt1 = logs["stt"].with_name(logs["stt"].name + ".1")
    assert ltl.erase_all_text(ANN) > 0
    # router: ann's lines go WHOLE (live + rotated); an untagged / @unknown / generic @guest line's text is cleared as on main
    assert [(r["utt"][0], r.get("utt_text"), r.get("owner")) for r in rows(router1)] == [("0", None, None), ("2", "bob rotated", BOB)]
    assert [(r["utt"][0], r.get("owner")) for r in rows(logs["router"])] == [
        ("3", None), ("5", BOB), ("6", ltl.GUEST_TAG), ("7", ltl.UNKNOWN_TAG), ("8", ltl.NAMED_GUEST_TAG)]
    assert [r.get("utt_text") for r in rows(logs["router"])] == [None, "bob", None, None, "named"]
    assert [r["text"] for r in rows(logs["miss"])] == ["bob", "named"]
    assert rows(stt1) == [] and [r["transcript"] for r in rows(logs["stt"])] == ["bob", "named"]
    snapshot = {k: p.read_bytes() for k, p in {**logs, "r1": router1}.items()}
    assert ltl.erase_all_text(ANN) == 0                                                    # a second erase is a no-op
    assert {k: p.read_bytes() for k, p in {**logs, "r1": router1}.items()} == snapshot


def test_an_erase_for_an_id_that_names_no_member_is_mains_household_wide_erase(logs):
    _seed(logs)
    ltl.erase_all_text("guest")
    assert rows(logs["miss"]) == [] and rows(logs["stt"]) == []
    assert all("utt_text" not in r for r in rows(logs["router"]))


def test_a_row_appended_while_the_erase_rewrites_is_judged_not_lost(logs, monkeypatch):
    """A writer that reached the old inode mid-pass (the defence for a writer outside the lock): bob's row survives the rewrite,
    ann's row is erased. Deterministic: the row is appended from inside the pass's own line filter, no sleeps."""
    monkeypatch.setattr(ltl, "_SETTLE_S", 0.0)
    logs["miss"].write_text(_tag(miss("ann first"), ANN) + "\n" + _tag(miss("bob first"), BOB) + "\n")
    real = ltl._strip_or_drop
    fired = []

    def during(log, line, **kw):
        if log is ltl.INTENT_MISSES and not fired:
            fired.append(1)
            with open(logs["miss"], "a") as fh:                                # same inode the pass is reading
                fh.write(_tag(miss("bob late"), BOB) + "\n" + _tag(miss("ann late"), ANN) + "\n")
        return real(log, line, **kw)
    monkeypatch.setattr(ltl, "_strip_or_drop", during)
    ltl.erase_all_text(ANN)
    assert [r["text"] for r in rows(logs["miss"])] == ["bob first", "bob late"]


def test_an_append_waits_out_the_erase_lock_and_then_lands(logs):
    """The erase holds the writers' lock for the whole pass: an append inside it is refused (main's rule), and the next append after
    the pass lands intact beside the survivors. Lock held deterministically via ``locked()``."""
    logs["miss"].write_text(_tag(miss("bob"), BOB) + "\n")
    with ltl.locked(ltl.INTENT_MISSES):
        result = []
        t = threading.Thread(target=lambda: result.append(ltl.append_line(ltl.INTENT_MISSES, miss("mid"), owner=BOB)))
        t.start()
        t.join()
    assert result == [False]
    ltl.erase_all_text(ANN)
    assert ltl.append_line(ltl.INTENT_MISSES, miss("after"), owner=BOB) is True
    assert [r["text"] for r in rows(logs["miss"])] == ["bob", "after"]


# ── retention and rotation, unchanged ───────────────────────────────────────────────────────────────────────────────────────────

def test_retention_ages_tagged_lines_exactly_like_untagged_ones(logs):
    now = 2_000_000_000.0
    old, new = now - 45 * 86400, now - 86400
    logs["miss"].write_text("\n".join([_tag(miss("old ann", old), ANN), miss("old untagged", old), _tag(miss("new bob", new), BOB)]) + "\n")
    logs["router"].write_text("\n".join([_tag(shadow("a" * 12, "old", old), ANN), _tag(shadow("b" * 12, "new", new), BOB)]) + "\n")
    out = ltl.sweep(now)
    assert out["intent_misses"] == 2 and out["router_shadow"] == 1
    assert [(r["text"], r["owner"]) for r in rows(logs["miss"])] == [("new bob", BOB)]
    assert [(r.get("utt_text"), r["owner"]) for r in rows(logs["router"])] == [(None, ANN), ("new", BOB)]


def test_size_rotation_keeps_tagged_lines_and_the_erase_reaches_the_rotated_segment(logs):
    ltl.append_line(ltl.VOICE_STT, stt("ann one"), owner=ANN)
    ltl.append_line(ltl.VOICE_STT, stt("bob one"), owner=BOB, max_bytes=1)             # rotates the first line to .1
    rotated = logs["stt"].with_name(logs["stt"].name + ".1")
    assert [r["owner"] for r in rows(rotated)] == [ANN] and [r["owner"] for r in rows(logs["stt"])] == [BOB]
    ltl.erase_all_text(ANN)
    assert rows(rotated) == [] and [r["transcript"] for r in rows(logs["stt"])] == ["bob one"]


# ── flag off: main's behaviour ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_flag_off_lines_are_byte_identical_and_need_no_new_module(logs, monkeypatch):
    import semantic_router as sr

    monkeypatch.setenv("ZOE_TEXT_LOG_OWNER_TAG", "off")
    _acting(monkeypatch, ANN)
    before = set(sys.modules)
    sr._append_shadow_line(str(logs["router"]), shadow("a" * 12, "lamp"))
    ltl.append_line(ltl.INTENT_MISSES, miss("a miss"), owner=ANN)
    line = stt("words")
    ltl.append_line(ltl.VOICE_STT, line, owner=ANN)
    contextvars.copy_context().run(ltl.note_owner, ANN)
    assert set(sys.modules) == before
    assert logs["router"].read_text() == shadow("a" * 12, "lamp") + "\n"
    assert logs["miss"].read_text() == miss("a miss") + "\n"
    assert logs["stt"].read_text() == line + "\n"


def test_flag_off_the_member_erase_is_mains_household_wide_clear(logs, monkeypatch, tmp_path):
    _seed(logs)
    monkeypatch.setenv("ZOE_TEXT_LOG_OWNER_TAG", "off")
    files = list(logs.values()) + [p.with_name(p.name + ".1") for p in (logs["router"], logs["stt"])]
    ref = {p: p.read_bytes() for p in files}
    n_with_id = ltl.erase_all_text(ANN)
    after_with_id = {p: p.read_bytes() for p in files}
    for p, data in ref.items():                                                         # main's call (no user id) on the same input
        p.write_bytes(data)
    assert ltl.erase_all_text() == n_with_id
    assert {p: p.read_bytes() for p in files} == after_with_id
    assert rows(logs["miss"]) == [] and rows(logs["stt"]) == [] and all("utt_text" not in r for r in rows(logs["router"]))


# ── the voice STT line waits for the turn's speaker ─────────────────────────────────────────────────────────────────────────────

async def test_a_held_stt_line_is_written_unchanged_once_the_speaker_is_identified(logs):
    """Negative control: make ``append_line`` ignore ``hold`` -> the line is written at STT time tagged by the request principal."""
    line = stt("ann speaking")
    assert ltl.append_line(ltl.VOICE_STT, line, ltl.writer_epoch(), hold=True) is True
    assert rows(logs["stt"]) == []                                             # held: the speaker is not known yet
    ltl.turn_identified(ANN)
    assert ltl.drain_held_writes()
    assert logs["stt"].read_text() == _tag(line, ANN) + "\n"                 # exactly as built, plus the tag
    ltl.append_line(ltl.INTENT_MISSES, miss("later in the turn"))             # the turn's later lines are theirs too
    assert rows(logs["miss"])[-1]["owner"] == ANN
    ltl.erase_all_text(ANN)                                                    # and the member erase removes them
    assert rows(logs["stt"]) == [] and rows(logs["miss"]) == []


@pytest.mark.parametrize("principal,tag", [(None, ltl.UNKNOWN_TAG), ("guest", ltl.GUEST_TAG)])
async def test_a_held_stt_line_is_still_written_when_the_turn_never_identifies(logs, monkeypatch, principal, tag):
    """A line never attributed carries the request's principal; with nobody (or a generic guest) behind the request it is
    cannot-tell, which every member's erase clears. Negative control: drop the task done-callback in ``open_turn`` -> the line is
    lost."""
    import asyncio

    _acting(monkeypatch, principal)                                            # the request principal at STT time

    async def transcribe_only():
        ltl.append_line(ltl.VOICE_STT, stt("never identified"), hold=True)
    await asyncio.create_task(transcribe_only())
    await asyncio.sleep(0)                                                     # the done callback runs on the next loop pass
    assert [(r["transcript"], r["owner"]) for r in rows(logs["stt"])] == [("never identified", tag)]
    logs["stt"].write_text(logs["stt"].read_text() + _tag(stt("bob's"), BOB) + "\n")
    ltl.erase_all_text(ANN)                                                    # cannot tell whose: a member erase clears it
    assert [r["transcript"] for r in rows(logs["stt"])] == ["bob's"]


async def test_a_voice_turn_identified_after_the_audio_tags_its_stt_line_with_the_member(logs, monkeypatch):
    """The real ``voice_command``: the STT line was built before the turn; the panel's fresh PIN member is resolved inside it and
    the held line (and the turn's later lines) carry that member, not the panel's generic principal. Negative control: pass the raw
    request principal to ``turn_identified`` instead of ``effective_user`` -> the line is tagged ``@guest``."""
    from routers import voice_tts
    from test_voice_identity_freshness import _ts
    from test_voice_path_identity import PANEL_A, _KeyedStore, _cmd, _device, _wire

    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    store.sessions[PANEL_A] = {"user_id": "u-pin", "last_seen_at": _ts(30)}    # a member who just signed in with their PIN
    _acting(monkeypatch, "guest")
    voice_tts._log_voice_stt_sample(route="turn", panel_id=PANEL_A, audio_bytes=1, suffix=".wav", transcript="whats on")
    assert rows(logs["stt"]) == []
    assert await _cmd(seen, _device(PANEL_A), panel_id=PANEL_A) == "u-pin"
    got = rows(logs["stt"])
    assert [(r["transcript"], r["owner"]) for r in got] == [("whats on", "u-pin")]
    ltl.append_line(ltl.INTENT_MISSES, miss("a miss after it"))
    assert rows(logs["miss"])[-1]["owner"] == "u-pin"


async def test_flag_off_the_stt_line_is_written_at_stt_time_byte_identical(logs, monkeypatch):
    monkeypatch.setenv("ZOE_TEXT_LOG_OWNER_TAG", "off")
    line = stt("written now")
    assert ltl.append_line(ltl.VOICE_STT, line, hold=True) is True
    assert logs["stt"].read_text() == line + "\n"                              # main's write, at main's point
    ltl.turn_identified(ANN)
    assert logs["stt"].read_text() == line + "\n"


# ── every line a voice turn writes before its speaker is resolved waits for it (review #3007) ─────────────────────────────────────

def _routing_router(monkeypatch, path: Path):
    """``semantic_router`` for ``voice_command``: enabled, and ``route`` writes its shadow line through the REAL writer (as
    ``_head_shadow`` / ``_log_two_stage`` do), before the turn's speaker is resolved."""
    import types

    sr = _REAL_SR                                     # ``_wire`` has already put a stub in ``sys.modules``

    def route(text):
        sr._append_shadow_line(str(path), shadow("d" * 12, text))
        return {"routed": "chat", "domain": "chat", "score": 0.5, "ms": 1.0, "scores": {}}

    monkeypatch.setitem(sys.modules, "semantic_router", types.SimpleNamespace(is_enabled=lambda: True, route=route))


@pytest.mark.parametrize("principal", ["guest", BOB])
async def test_a_pin_resolved_turn_tags_its_router_line_with_the_member_and_their_erase_removes_it(logs, monkeypatch, principal):
    """A device turn whose speaker is a fresh PIN member, resolved INSIDE ``voice_command`` after the router has logged the
    utterance. The router line carries that member (not the request principal: ``@guest``, or worse another member, whose tag would
    survive the real speaker's erase) and is gone after their erase; another member's line stays.
    Negative control: drop ``open_turn()`` in ``voice_command`` -> the router line is tagged with ``principal`` at route time."""
    from routers import voice_tts
    from test_voice_identity_freshness import _ts
    from test_voice_path_identity import PANEL_A, _KeyedStore, _cmd, _device, _wire

    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    _routing_router(monkeypatch, logs["router"])
    store.sessions[PANEL_A] = {"user_id": "u-pin", "last_seen_at": _ts(30)}    # a member who just signed in with their PIN
    _acting(monkeypatch, principal)
    logs["router"].write_text(_tag(shadow("b" * 12, "bob's own"), BOB) + "\n")   # another member's line, already there
    assert await _cmd(seen, _device(PANEL_A), panel_id=PANEL_A) == "u-pin"
    assert [(r["utt"][0], r["owner"]) for r in rows(logs["router"])] == [("b", BOB), ("d", "u-pin")]
    ltl.erase_all_text("u-pin")
    assert [(r["utt"][0], r["owner"]) for r in rows(logs["router"])] == [("b", BOB)]


async def test_a_router_line_written_off_the_loop_waits_for_the_speaker(logs, monkeypatch):
    """``route`` runs in ``asyncio.to_thread`` (the copied context sees the turn's hold): its line is held with the STT line and
    both are tagged with the resolved speaker; a turn that never resolves one leaves its router line with the request's principal
    (``BOB``): his erase removes it, another member's does not.
    Negative control: tag in ``submit_line`` without consulting ``_HELD`` -> the router line is tagged with the principal."""
    import asyncio

    import semantic_router as sr

    _acting(monkeypatch, BOB)

    async def turn(identify):
        before = (len(rows(logs["router"])), len(rows(logs["stt"])))
        ltl.append_line(ltl.VOICE_STT, stt("heard"), hold=True)
        assert await asyncio.to_thread(sr._append_shadow_line, str(logs["router"]), shadow("e" * 12, "heard")) is True
        assert (len(rows(logs["router"])), len(rows(logs["stt"]))) == before    # both held: nobody is known yet
        if identify:
            ltl.turn_identified(ANN)
    await asyncio.create_task(turn(True))
    assert [r["owner"] for r in rows(logs["router"])] == [ANN] and [r["owner"] for r in rows(logs["stt"])] == [ANN]
    await asyncio.create_task(turn(False))
    await asyncio.sleep(0)
    assert [r["owner"] for r in rows(logs["router"])] == [ANN, BOB]
    ltl.erase_all_text("u-cat")                                                 # another member's erase keeps both
    assert [r["owner"] for r in rows(logs["router"])] == [ANN, BOB]
    ltl.erase_all_text(BOB)                                                     # the principal's erase removes his
    assert [r["owner"] for r in rows(logs["router"])] == [ANN]


# ── a resolved turn's held lines are appended OFF the event loop, in order (review #3007) ─────────────────────────────────────────

class _LoopGuardLock:
    """A log write lock that fails if it is taken on the event-loop thread (a flush there could wait on a rewrite pass)."""

    def __init__(self, loop_thread: int) -> None:
        self._lock, self._loop, self.threads = threading.Lock(), loop_thread, []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if threading.get_ident() == self._loop:
            raise AssertionError("text-log write lock taken on the event loop thread")
        self.threads.append(threading.get_ident())
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()


async def test_a_resolved_turn_writes_its_held_lines_off_the_loop_in_order(logs, monkeypatch):
    """``turn_identified`` runs on the loop: the held STT and router lines, and the turn's later lines written from the loop, are
    appended on the held-line writer thread, never under a write lock taken on the loop, and land in the order they were written.
    Negative control: write the batch inline in ``_write_off_loop`` -> the guard lock raises on the loop and the lines are lost."""
    import asyncio

    import semantic_router as sr

    loop_thread = threading.get_ident()
    stt_lock, router_lock = _LoopGuardLock(loop_thread), _LoopGuardLock(loop_thread)
    monkeypatch.setattr(ltl, "_VOICE_STT_LOCK", stt_lock)
    monkeypatch.setattr(sr, "_shadow_write_lock", router_lock)

    async def turn():
        ltl.append_line(ltl.VOICE_STT, stt("first"), hold=True)
        await asyncio.to_thread(sr._append_shadow_line, str(logs["router"]), shadow("f" * 12, "first"))
        ltl.turn_identified(ANN)                                               # on the loop thread
        ltl.append_line(ltl.VOICE_STT, stt("second"))                          # the turn's later lines, also from the loop
        sr._append_shadow_line(str(logs["router"]), shadow("g" * 12, "second"))
    await asyncio.create_task(turn())
    assert [(r["transcript"], r["owner"]) for r in rows(logs["stt"])] == [("first", ANN), ("second", ANN)]
    assert [(r["utt"][0], r["owner"]) for r in rows(logs["router"])] == [("f", ANN), ("g", ANN)]
    assert stt_lock.threads and router_lock.threads and loop_thread not in stt_lock.threads + router_lock.threads


# ── a transcription never attributed to a speaker is the authenticated member's (review #3007) ───────────────────────────────────

async def test_a_member_transcription_never_identified_is_tagged_with_that_member(logs, monkeypatch):
    """``/voice/transcribe`` authenticated as a member transcribes and ends: no speaker is ever resolved, so the STT line carries
    the request's principal - that member's erase removes it, another member's does not. Negative control: drop
    ``principal=caller`` in ``_log_voice_stt_sample`` -> the line is ``@unknown`` and the other member's erase clears it."""
    import asyncio
    import base64

    from routers import voice_tts

    async def fake_stt(wav_path, *a, **kw):
        return "only transcribed"
    monkeypatch.setattr(voice_tts, "_transcribe_audio", fake_stt)
    caller = {"source": "session", "user_id": BOB, "role": "member", "via_relay": False}
    payload = {"audio_base64": base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE").decode(), "panel_id": "p-test"}
    got = await asyncio.create_task(voice_tts.voice_transcribe(payload, caller=caller))
    assert got["text"] == "only transcribed"
    await asyncio.sleep(0)                                                     # the done callback runs on the next loop pass
    assert [(r["transcript"], r["owner"]) for r in rows(logs["stt"])] == [("only transcribed", BOB)]
    ltl.erase_all_text(ANN)
    assert [r["owner"] for r in rows(logs["stt"])] == [BOB]
    ltl.erase_all_text(BOB)
    assert rows(logs["stt"]) == []


@pytest.mark.parametrize("match", ["named-guest", "member"])
async def test_a_mid_turn_match_tags_a_never_identified_turn_not_the_signed_in_member(logs, monkeypatch, match):
    """``/turn_stream`` opens the hold at STT under a signed-in member (ANN); ``voice_command`` then matches the voice - a named
    guest, or another member (BOB) - and calls ``open_turn`` again, and the turn fails before ``turn_identified``. The held line
    carries that latest match, not ANN: ANN's erase keeps it (and, for BOB, his own erase removes it). Negative control: refresh the
    reused hold only while its tag is cannot-tell (the previous ``open_turn``) -> the line is ANN's and her erase removes it."""
    import asyncio

    state = {"guest": None}
    monkeypatch.setattr(named_guests, "current", lambda: state["guest"])
    caller = {"source": "session", "user_id": ANN, "role": "member"}

    async def turn():
        ltl.append_line(ltl.VOICE_STT, stt("said by someone else"), hold=True, principal=caller)
        if match == "named-guest":
            state["guest"] = object()                                          # voice_command binds the matched guest
            ltl.open_turn(caller, None)
        else:
            ltl.open_turn(caller, BOB)                                         # the voice matched BOB
        state["guest"] = None
        raise RuntimeError("the turn fails before its speaker is final")
    with pytest.raises(RuntimeError):
        await asyncio.create_task(turn())
    await asyncio.sleep(0)                                                     # the done callback runs on the next loop pass
    want = ltl.NAMED_GUEST_TAG if match == "named-guest" else BOB
    assert [(r["transcript"], r["owner"]) for r in rows(logs["stt"])] == [("said by someone else", want)]
    ltl.erase_all_text(ANN)                                                    # the signed-in member's erase keeps it
    assert [r["owner"] for r in rows(logs["stt"])] == [want]
    if match == "member":
        ltl.erase_all_text(BOB)
        assert rows(logs["stt"]) == []
