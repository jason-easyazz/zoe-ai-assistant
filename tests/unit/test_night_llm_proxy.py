"""scripts/night/night_llm_proxy.py against a fake llama-server: no model, no network beyond loopback."""
from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import math
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("night_llm_proxy", REPO / "scripts" / "night" / "night_llm_proxy.py")
nlp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nlp)

SECRET = "zebra-quilt-umbrella"          # invented text that must never reach the stats file


def reply(content: str = "", reasoning: str = "", finish: str = "stop") -> bytes:
    msg = {"role": "assistant", "content": content}
    if reasoning:
        msg["reasoning_content"] = reasoning
    return json.dumps({"choices": [{"message": msg, "finish_reason": finish}],
                       "usage": {"prompt_tokens": 11, "completion_tokens": 7}}).encode()


class FakeUpstream:
    """Answers each POST with the next scripted (status, bytes), recording every raw request body (``seen``) and its headers (``headers``, lower-cased names)."""

    def __init__(self, replies: "list[tuple[int, bytes]]", delays: "tuple[float, ...]" = ()):
        self.replies, self.seen, self.headers, self.delays = list(replies), [], [], list(delays)    # delays[i]: seconds before answering request i
        up = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                return

            def do_POST(self):  # noqa: N802
                up.headers.append({k.lower(): v for k, v in self.headers.items()})
                up.seen.append((self.path, self.rfile.read(int(self.headers.get("Content-Length") or 0))))
                status, data = up.replies.pop(0) if up.replies else (200, reply("{}"))
                if up.delays:
                    time.sleep(up.delays.pop(0))
                try:
                    self.send_response(status)
                    self._answer(data)
                except OSError:                            # the proxy gave up on this call first: nobody is listening
                    pass

            def _answer(self, data):
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def sent(self, i: int) -> dict:
        return json.loads(self.seen[i][1])

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def run(tmp_path):
    made = []

    def _run(profile: str, replies, body):
        up = FakeUpstream(replies)
        px = nlp.NightLLMProxy(up.url, profile, stats_path=str(tmp_path / "stats.json")).start()
        made.append((up, px, None))
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=10)
        conn.request("POST", "/v1/chat/completions", body=raw, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        out = (resp.status, resp.read())
        made[-1] = (up, px, resp.getheader("Content-Type"))
        conn.close()
        return up, px, out

    _run.content_type = lambda: made[-1][2]
    yield _run
    for up, px, *_ in made:
        px.stop()
        up.close()


JOB = {"model": "local", "messages": [{"role": "user", "content": SECRET}], "max_tokens": 200, "temperature": 0, "stream": False}


def test_12b_is_byte_for_byte(run):
    raw = b'{"model":"local",  "messages":[{"role":"user","content":"' + SECRET.encode() + b'"}],"max_tokens":200}'
    upstream_reply = reply("let me think about it", reasoning="inner") + b"  "
    up, px, (status, data) = run("12b", [(200, upstream_reply)], raw)
    assert up.seen == [("/v1/chat/completions", raw)]
    assert (status, data) == (200, upstream_reply)       # body, status and Content-Type: the other headers are rebuilt
    assert run.content_type() == "application/json; charset=utf-8"
    assert px.stats()["retries"] == 0 and px.timeout_scale == 1.0


def test_26b_adds_room_budget_and_strips_reasoning(run):
    up, px, (status, data) = run("26b-tuned", [(200, reply('{"ok": 1}', reasoning="r" * 40))], JOB)
    sent = up.sent(0)
    assert sent["max_tokens"] == 200 + 768 + nlp.REPLY_ROOM_AFTER_BUDGET
    assert sent["chat_template_kwargs"] == {"enable_thinking": True} and sent["thinking_budget_tokens"] == 768
    msg = json.loads(data)["choices"][0]["message"]
    assert status == 200 and msg == {"role": "assistant", "content": '{"ok": 1}'}
    st = px.stats()
    assert (st["calls"], st["calls_ok"], st["retries"], st["reasoning_chars_stripped"]) == (1, 1, 0, 40)
    assert px.timeout_s > 600 and px.timeout_scale > 2


@pytest.mark.parametrize("off", [{"chat_template_kwargs": {"enable_thinking": False}}, {"enable_thinking": False}])
def test_explicit_thinking_off_is_respected_unchanged(run, off):
    raw = json.dumps({**JOB, **off}).encode()
    up, px, (status, data) = run("26b-tuned", [(200, reply("plain"))], raw)
    assert up.seen[0][1] == raw and status == 200
    assert px.stats()["think_kept_off"] == 1 and px.stats()["think_added"] == 0


@pytest.mark.parametrize("bad,counter", [
    (reply("", reasoning="all thought"), "empty_after_thinking"),
    (reply('{"items": [', finish="length"), "length_cut"),
    (reply("The user wants a summary. I must not mention names."), "leaked"),
    (reply("<think>hmm</think> answer"), "leaked"),
])
def test_each_trigger_retries_once_with_thinking_off(run, bad, counter):
    up, px, (status, data) = run("26b-tuned", [(200, bad), (200, reply('{"ok": 2}'))], JOB)
    assert len(up.seen) == 2
    retry = up.sent(1)
    assert retry["chat_template_kwargs"] == {"enable_thinking": False}
    assert retry["max_tokens"] == 200 and "thinking_budget_tokens" not in retry
    assert json.loads(data)["choices"][0]["message"]["content"] == '{"ok": 2}'
    st = px.stats()
    assert (st["retries"], st[counter], st["retry_bad"], st["calls_ok"]) == (1, 1, 0, 1)


def test_second_bad_reply_is_returned_without_a_loop(run):
    second = reply("Let me check the rules again.", reasoning="x")
    up, px, (status, data) = run("26b-tuned", [(200, reply("", reasoning="y")), (200, second), (200, reply("never"))], JOB)
    assert len(up.seen) == 2 and status == 200
    assert json.loads(data)["choices"][0]["message"] == {"role": "assistant", "content": "Let me check the rules again."}
    assert px.stats()["retries"] == 1 and px.stats()["retry_bad"] == 1


def test_stats_hold_no_text(run, tmp_path):
    run("26b-tuned", [(200, reply("", reasoning=SECRET)), (200, reply(SECRET))], JOB)
    text = (tmp_path / "stats.json").read_text()
    assert SECRET not in text and "zebra" not in text
    assert json.loads(text)["calls"] == 1


@pytest.mark.parametrize("profile", ["12b", "26b-tuned"])
def test_stream_is_refused(run, profile):
    up, px, (status, data) = run(profile, [], {**JOB, "stream": True})
    assert status == 400 and "stream" in json.loads(data)["error"]["message"]
    assert up.seen == [] and px.stats()["stream_refused"] == 1


def test_binds_loopback_only_and_stops():
    with nlp.NightLLMProxy("http://127.0.0.1:9", "12b") as px:
        assert px._srv.server_address[0] == "127.0.0.1" and px.port > 0
        assert px.url == f"http://127.0.0.1:{px.port}/v1"
    assert px._srv is None
    with pytest.raises(ValueError):
        nlp.NightLLMProxy("http://127.0.0.1:9", "nope")


MARK = "MARKER-household-words"


def test_text_in_usage_is_never_printed_and_still_answers(run, capfd):
    bad_usage = json.dumps({"choices": [{"message": {"content": '{"ok": 3}'}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": MARK, "completion_tokens": [MARK], "completion_tokens_details": MARK}}).encode()
    up, px, (status, data) = run("26b-tuned", [(200, bad_usage)], JOB)
    assert status == 200 and json.loads(data)["choices"][0]["message"]["content"] == '{"ok": 3}'
    out, err = capfd.readouterr()
    assert MARK not in out + err and px.stats()["prompt_tokens"] == 0


def test_any_handler_error_is_a_plain_502_with_its_type_only(run, capfd, monkeypatch):
    def boom(_body):
        raise ValueError(MARK)
    monkeypatch.setattr(nlp, "why_bad", boom)
    up, px, (status, data) = run("26b-tuned", [(200, reply("x"))], JOB)
    out, err = capfd.readouterr()
    assert status == 502 and MARK not in data.decode() + out + err and "ValueError" in data.decode()
    assert px.stats()["handler_errors"] == 1


def test_thinking_off_reply_is_still_stripped(run):
    raw = json.dumps({**JOB, "chat_template_kwargs": {"enable_thinking": False}}).encode()
    up, px, (status, data) = run("26b-tuned", [(200, reply("plain", reasoning="hidden")), (200, reply("never"))], raw)
    assert up.seen[0][1] == raw and len(up.seen) == 1
    assert json.loads(data)["choices"][0]["message"] == {"role": "assistant", "content": "plain"}


def test_a_bad_later_choice_triggers_the_retry(run):
    two = json.dumps({"choices": [{"message": {"content": '{"a": 1}'}, "finish_reason": "stop"},
                                  {"message": {"content": "Let me think first."}, "finish_reason": "stop"}]}).encode()
    up, px, (status, data) = run("26b-tuned", [(200, two), (200, reply('{"ok": 4}'))], {**JOB, "n": 2})
    assert len(up.seen) == 2 and px.stats()["leaked"] == 1


def test_the_timeout_scale_covers_a_thinking_call_plus_its_retry_at_the_base_timeout():
    """Review on #2911: the scale budgeted one upstream timeout plus the base while the retry also got the full timeout, so a caller following the scale timed out before a
    valid retry finished. The retry now gets the base; the scale must cover both calls."""
    p = nlp.PROFILES["26b-tuned"]
    base, first = p["base_timeout_s"], nlp.upstream_timeout_s(p)
    assert first == base + (768 + nlp.REPLY_ROOM_AFTER_BUDGET) / p["decode_tps_floor"]
    assert nlp.timeout_scale(p) * base >= first + base                         # worst case of one job call: the thinking call timing out, then the base-timeout retry
    assert nlp.timeout_scale(p) * base - (first + base) < 0.1 * base          # rounded up to 0.1, not padded further
    assert nlp.timeout_scale(nlp.PROFILES["12b"]) == 1.0


def test_the_retry_and_a_thinking_off_call_use_the_base_timeout_the_thinking_call_the_full_one(run, monkeypatch):
    seen = []
    orig = nlp._Handler._upstream

    def spy(self, method, body, timeout_s=None):
        seen.append(self.server.proxy.timeout_s if timeout_s is None else timeout_s)
        return orig(self, method, body, timeout_s)

    monkeypatch.setattr(nlp._Handler, "_upstream", spy)
    up, px, _ = run("26b-tuned", [(200, reply("", reasoning="y")), (200, reply('{"ok": 3}'))], JOB)
    assert seen == [px.timeout_s, px.base_timeout_s] and px.base_timeout_s == 600.0 < px.timeout_s
    seen.clear()
    run("26b-tuned", [(200, reply("plain"))], {**JOB, "chat_template_kwargs": {"enable_thinking": False}})
    assert seen == [600.0]


def test_only_names_the_server_honours_are_sent():
    """llama.cpp tools/server/server-common.cpp: thinking is ``chat_template_kwargs.enable_thinking``, the per-request budget ``thinking_budget_tokens``
    (``reasoning_budget_tokens`` and a per-request budget message are overwritten there)."""
    on, off = nlp.with_thinking(dict(JOB), nlp.PROFILES["26b-tuned"]), nlp.without_thinking(dict(JOB))
    assert set(on) - set(JOB) == {"chat_template_kwargs", "thinking_budget_tokens"} and set(off) - set(JOB) == {"chat_template_kwargs"}
    for body in (on, off):
        assert not {"reasoning_budget_tokens", "reasoning_budget_message", "enable_thinking"} & set(body)


@pytest.mark.parametrize("base", [15.0, 60.0, 600.0, 1500.0])
def test_for_any_caller_base_the_thinking_call_and_its_retry_fit_inside_base_times_the_scale(base):
    """A caller with its own model-call timeout B waits B x timeout_scale. With the caller's B on the request (``CALLER_TIMEOUT_HEADER``), the proxy's two upstream
    timeouts sum to at most that, whatever B is; at the profile base (600 s) the first call still gets its full thinking room."""
    p = nlp.PROFILES["26b-tuned"]
    first, retry = nlp.call_timeouts(p, base)
    assert first > 0 and retry == base and first + retry <= base * nlp.timeout_scale(p)
    if base >= p["base_timeout_s"]:
        assert first >= nlp.upstream_timeout_s(p)                                 # the full thinking room still fits at (and above) the profile base
    assert nlp.call_timeouts(p, None) == (nlp.upstream_timeout_s(p), p["base_timeout_s"])        # no header: the 600 s profile base, as before


@pytest.mark.parametrize("raw", ["", "abc", "0", "-5", "nan", "inf", "1e9"])
def test_a_missing_or_absurd_caller_timeout_header_is_ignored(raw):
    assert nlp.caller_base_s(raw) is None


def test_the_caller_timeout_header_bounds_both_upstream_calls_and_is_not_forwarded(run, monkeypatch):
    """Negative control (run once): the proxy forwarding the header (``x-zoe-timeout-s`` added to its forwarded names in ``_Handler._upstream``) fails the last assert."""
    seen = []
    orig = nlp._Handler._upstream

    def spy(self, method, body, timeout_s=None):
        seen.append(timeout_s)
        return orig(self, method, body, timeout_s)

    monkeypatch.setattr(nlp._Handler, "_upstream", spy)
    up = FakeUpstream([(200, reply("", reasoning="y")), (200, reply('{"ok": 4}'))])
    px = nlp.NightLLMProxy(up.url, "26b-tuned").start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=10)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(JOB).encode(),
                     headers={"Content-Type": "application/json", nlp.CALLER_TIMEOUT_HEADER: "15"})
        assert conn.getresponse().status == 200
        conn.close()
    finally:
        px.stop()
        up.close()
    assert seen == list(nlp.call_timeouts(nlp.PROFILES["26b-tuned"], 15.0)) and sum(seen) <= 15.0 * px.timeout_scale
    assert len(up.headers) == 2 and "content-type" in up.headers[0]                                   # both upstream calls were recorded with their headers
    assert all(nlp.CALLER_TIMEOUT_HEADER.lower() not in h for h in up.headers)                          # ... and neither carried the caller's header


def test_the_clean_read_through_a_real_26b_tuned_proxy_gets_the_profile_and_the_upstream_answer(monkeypatch, tmp_path):
    """End to end on loopback: ``omi_repass_clean.llm_from_url`` (its real httpx client, scaled as the window scales it) -> a REAL ``NightLLMProxy`` on the
    26b-tuned profile -> a fake llama-server. The clean read sends ``enable_thinking: false`` itself, so the profile's rule for that request is: sent to the
    server UNCHANGED (no thinking budget, no added token room), never retried, the reply's ``reasoning_content`` stripped, and the upstream call held to the
    caller's own base from ``X-Zoe-Timeout-S`` (90 s), which is not forwarded. The caller gets the server's answer.
    Negative control (run once): the same test on the ``12b`` profile fails (the upstream call gets no caller-base timeout: [None] != [90.0])."""
    import asyncio
    import omi_repass_clean as orc
    monkeypatch.setenv("ZOE_DIGEST_LLM_TIMEOUT_SCALE", str(nlp.timeout_scale(nlp.PROFILES["26b-tuned"])))
    timeouts = []
    orig = nlp._Handler._upstream

    def spy(self, method, body, timeout_s=None):
        timeouts.append(timeout_s)
        return orig(self, method, body, timeout_s)

    monkeypatch.setattr(nlp._Handler, "_upstream", spy)
    up = FakeUpstream([(200, reply("we went to the shops", reasoning="r" * 25))])
    try:
        with nlp.NightLLMProxy(up.url, "26b-tuned", stats_path=str(tmp_path / "stats.json")) as px:
            text = "we um went to the the shops"
            answer = asyncio.run(orc.llm_from_url(px.url, "night-model")(text))
            st = px.stats()
    finally:
        up.close()
    assert answer == "we went to the shops"
    assert len(up.seen) == 1 and up.seen[0][0] == "/v1/chat/completions"
    assert up.sent(0) == orc.request(text, "night-model")                                          # the job's own request, unchanged (thinking kept off)
    assert up.sent(0)["chat_template_kwargs"] == {"enable_thinking": False} and "thinking_budget_tokens" not in up.sent(0)
    assert nlp.CALLER_TIMEOUT_HEADER.lower() not in up.headers[0]
    assert timeouts == [90.0]                                                                        # the caller's base, from its header
    assert (st["calls"], st["calls_ok"], st["think_kept_off"], st["think_added"], st["retries"], st["reasoning_chars_stripped"]) == (1, 1, 1, 0, 0, 25)


def _timed_call(up, base_s):
    """One job call through a real 26b-tuned proxy with the caller's base on the header; the caller waits base x timeout_scale, as a scaled night client does."""
    px = nlp.NightLLMProxy(up.url, "26b-tuned").start()
    wait = base_s * px.timeout_scale
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=wait)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(JOB).encode(),
                     headers={"Content-Type": "application/json", nlp.CALLER_TIMEOUT_HEADER: str(base_s)})
        resp = conn.getresponse()
        out = (resp.status, resp.read())
        conn.close()
    finally:
        px.stop()
    return out, time.monotonic() - t0, wait, px.stats()


def test_a_slow_thinking_call_then_its_retry_both_finish_inside_the_callers_wait():
    """End to end with a SLOW fake llama-server, scaled down to a 0.5 s caller base (W = 0.5 x 2.4 = 1.2 s): the thinking call answers after 0.3 s with an empty
    reply after thinking (a retry trigger), the thinking-off retry after 0.2 s. Both fit their header-derived budgets (0.69 s, 0.5 s), so the caller gets the
    retry's answer inside W."""
    up = FakeUpstream([(200, reply("", reasoning="y")), (200, reply('{"ok": 5}'))], delays=(0.3, 0.2))
    try:
        (status, data), took, wait, st = _timed_call(up, 0.5)
    finally:
        up.close()
    assert status == 200 and json.loads(data)["choices"][0]["message"]["content"] == '{"ok": 5}'
    assert len(up.seen) == 2 and up.sent(1)["chat_template_kwargs"] == {"enable_thinking": False}
    assert (st["retries"], st["empty_after_thinking"], st["calls_ok"]) == (1, 1, 1) and took < wait


def test_a_thinking_call_slower_than_its_budget_is_a_502_inside_the_callers_wait_and_is_not_retried():
    """The thinking call's upstream budget is B x (s - 1) - min(5 s, 0.02 B) = 0.69 s at B = 0.5; a server that takes 1.0 s is cut off there. As the proxy defines it,
    an upstream timeout is a transport failure (``_tuned`` catches OSError): a plain 502 naming the error type, counted in ``upstream_errors``, NOT a thinking-off
    retry, and it reaches the caller before its own wait (1.2 s) ends, so the job sees the proxy's answer rather than its own timeout.
    Negative control (run once): ``call_timeouts`` giving the thinking call the caller's whole wait (B x s) lets the 1.0 s reply through: 200, and this fails."""
    up = FakeUpstream([(200, reply('{"late": 1}'))], delays=(1.0,))
    try:
        (status, data), took, wait, st = _timed_call(up, 0.5)
    finally:
        up.close()
    assert status == 502 and "upstream unreachable (TimeoutError)" in data.decode()
    assert len(up.seen) == 1 and (st["retries"], st["upstream_errors"], st["calls_failed"]) == (0, 1, 1)
    first, _retry = nlp.call_timeouts(nlp.PROFILES["26b-tuned"], 0.5)
    assert first <= took < wait


# ── the measured-speed factor reaches the upstream deadlines (the window passes ``digest_timeout_scale`` as ``speed_scale``) ──

@pytest.mark.parametrize("speed", [1, 3, 8])
@pytest.mark.parametrize("base", [0.5, 10.0, 45.0, 600.0])
def test_with_a_speed_scale_both_upstream_calls_fit_inside_the_callers_scaled_wait(base, speed):
    """The caller waits B x ceil(k x s, 0.1) (``night_window.run_jobs``); the proxy's thinking call plus its retry must end inside that, and at k > 1 the thinking
    call gets k times the room it got unscaled."""
    p = nlp.PROFILES["26b-tuned"]
    first, retry = nlp.call_timeouts(p, base, speed)
    wait = base * math.ceil(speed * nlp.timeout_scale(p) * 10) / 10
    assert first > 0 and retry == base * speed and first + retry <= wait
    assert nlp.call_timeouts(p, base, 1) == nlp.call_timeouts(p, base)                     # k = 1 is the unscaled behaviour
    if speed > 1:
        assert first > nlp.call_timeouts(p, base)[0] * (speed - 0.1)


def _scaled_call(up, base_s, speed):
    """One job call through a real 26b-tuned proxy built with ``speed_scale``; the caller waits B x ceil(k x s, 0.1), as the window scales its jobs."""
    px = nlp.NightLLMProxy(up.url, "26b-tuned", speed_scale=speed).start()
    wait = base_s * math.ceil(speed * px.timeout_scale * 10) / 10
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=wait)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(JOB).encode(),
                     headers={"Content-Type": "application/json", nlp.CALLER_TIMEOUT_HEADER: str(base_s)})
        resp = conn.getresponse()
        out = (resp.status, resp.read())
        conn.close()
    finally:
        px.stop()
    return out, time.monotonic() - t0, wait, px.stats()


@pytest.mark.parametrize("speed, ok", [(3, True), (1, False)])
def test_a_thinking_call_that_fits_the_scaled_deadline_succeeds_at_scale_above_one_and_times_out_at_one(speed, ok):
    """A SLOW fake llama-server answers a valid thinking reply after 1.2 s; the caller's base is 0.5 s. Unscaled, the thinking call's deadline is
    0.5 x 1.4 - 0.01 = 0.69 s: cut (502, no retry). With the window's speed factor k = 3 (the caller waits 0.5 x 7.2 = 3.6 s) the deadline is 1.5 x 1.4 - 0.03 =
    2.07 s: the call succeeds, with its thinking, on the first try.
    Failing before (run once on origin/main 60d4e941a): ``NightLLMProxy`` took no speed factor, so every call got the k = 1 deadline (the 26B cut every thinking call)."""
    up = FakeUpstream([(200, reply('{"facts": 1}', reasoning="r" * 40))], delays=(1.2,))
    try:
        (status, data), took, wait, st = _scaled_call(up, 0.5, speed)
    finally:
        up.close()
    assert len(up.seen) == 1 and st["speed_scale"] == speed and took < wait
    if ok:
        assert status == 200 and json.loads(data)["choices"][0]["message"]["content"] == '{"facts": 1}'
        assert (st["calls_ok"], st["retries"], st["upstream_errors"], st["reasoning_chars_stripped"]) == (1, 0, 0, 40)
    else:
        assert status == 502 and "upstream unreachable (TimeoutError)" in data.decode()
        assert (st["calls_failed"], st["retries"], st["upstream_errors"]) == (1, 0, 1)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_an_absurd_speed_scale_is_refused(bad):
    with pytest.raises(ValueError):
        nlp.NightLLMProxy("http://127.0.0.1:9", "26b-tuned", speed_scale=bad)
