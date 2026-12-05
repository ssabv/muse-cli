"""D6 Telegram bridge turn-end fixes (T9): part keying, media claim rollback,
watermark-after-success, monitor watchdog, bounded waits.

Evidence: muse01 probes in ~/workspace/tmp/muse-cli-wait-design/
2b-probe-results-muse01.md (D6 follow-ups) + static findings in 1b/1c.
"""
import concurrent.futures
import json
import threading
import time
import types

import pytest

from muse_cli import cli
from muse_cli.telegram import tgapi, tgbot
from muse_cli.telegram.tgapi import TelegramAPI, TelegramError
from test_telegram import FakeTelegram, Server, ev

OWNER = 1001
TOKEN = "123456:" + "A" * 35


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(cli.PROFILE_ENV, raising=False)
    monkeypatch.delenv("MUSE_AUTO_APPROVE", raising=False)
    for attr in ("PROFILE", "CONFIG_DIR", "CONFIG_FILE", "COOKIES_FILE"):
        monkeypatch.setattr(cli, attr, getattr(cli, attr))
    cli.activate_profile(cli.DEFAULT_PROFILE)
    cli.ensure_config_dir()
    tgbot.write_private_json(tgbot.config_path(), {"token": TOKEN, "owner_id": OWNER,
                                                   "allowed_user_ids": [OWNER]})
    monkeypatch.setattr(cli, "POLL", 0)
    monkeypatch.setattr(cli, "RESUB_PAUSE", 0, raising=False)
    monkeypatch.setattr(tgbot, "QUEUE_RECHECK", 0.3, raising=False)
    return tmp_path


@pytest.fixture
def env(home):
    server = Server()
    tg = FakeTelegram()
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=server.connect), sync=True)
    bot.edit_interval = 0
    return types.SimpleNamespace(bot=bot, tg=tg, s=server, home=home)


def _turn(bot):
    turn_bot = types.SimpleNamespace(clock=time.time, edit_interval=1.0,
                                     profile=getattr(bot, "profile", None),
                                     muse=getattr(bot, "muse", None))
    return tgbot.Turn(turn_bot, OWNER, None, "Main")


def _line(name, payload):
    return json.dumps({"event": name, "payload": payload})


def test_part_key_unifies_message_id_and_message_seq():
    """A message whose start carries message_id and whose appends/done carry
    message_seq is ONE part: no duplicate, no truncation on resubscription."""
    turn = _turn(None)
    turn.on_event(_line("delta.message_start", {"message_id": "m1", "message_seq": 9}))
    turn.on_event(_line("delta.text_append", {"message_id": "m1", "text": "he"}))
    turn.on_event(_line("delta.text_append", {"message_seq": 9, "text": "llo"}))
    turn.on_event(_line("delta.message_done", {"message_seq": 9, "content": "hello"}))
    assert turn.body() == "hello"
    # A resubscription restart of the same message starts it over, once.
    turn.on_event(_line("delta.message_start", {"message_id": "m1", "message_seq": 9}))
    turn.on_event(_line("delta.text_append", {"message_seq": 9, "text": "hello"}))
    assert turn.body() == "hello"


def test_part_key_namespaces_ids_by_field():
    """F14: a message_id of "9" and a message_seq of 9 are DIFFERENT
    messages (a reused seq after a resubscribe must not merge into an
    earlier message that happens to share the bare string)."""
    turn = _turn(None)
    turn.on_event(_line("delta.message_start", {"message_id": "9"}))
    turn.on_event(_line("delta.text_append", {"message_id": "9", "text": "first"}))
    turn.on_event(_line("delta.message_start", {"message_seq": 9}))
    turn.on_event(_line("delta.text_append", {"message_seq": 9, "text": "second"}))
    assert turn.body() == "first\n\nsecond"


def test_failed_live_send_leaves_file_for_end_of_turn_retry(env):
    """Fix 7: a live file whose download fails is removed from
    live_order (send_media returns True even on failure), so the
    end-of-turn pass re-sends it instead of it vanishing from both."""
    r = {"path": "sandbox://x.png", "byte_len": len(b"FILE:sandbox://x.png"), "mime": "image/png"}
    turn = _turn(env.bot)
    turn.user_seq = 1
    env.s.download_error = True
    ev = json.loads(_line("delta.presentation", {
        "resources": [dict(r)], "chat_event_seq": 5}))
    env.bot.live_media(turn, ev)
    assert "sandbox://x.png" not in turn.live_order
    assert env.bot.media_sent(OWNER, None, 5, r) is False
    env.s.download_error = False
    res = {"replies": [{"seq": 6, "text": "here it is"}]}
    evs = [{"seq": 5, "event_name": "delta.presentation",
            "payload": {"resources": [dict(r)]}}]
    env.bot.finish_split(turn, res, evs, [], None)
    assert len(env.tg.docs) == 1


def test_await_claim_churn_is_capped(env):
    """F12: a chain of takeovers cannot keep a waiter following claims
    forever: after CLAIM_CHAIN_MAX hops it takes over, bounded."""
    bot = env.bot
    bot.claim_wait_seconds = 0.05
    aid = "a-churn"
    first = tgbot._InFlightClaim()
    with bot.lock:
        bot._inflight_claims[aid] = first
    stop = threading.Event()

    def churn():
        while not stop.is_set():
            with bot.lock:
                bot._inflight_claims[aid] = tgbot._InFlightClaim()
            time.sleep(0.02)

    t = threading.Thread(target=churn, daemon=True)
    t.start()
    out = {}

    def go():
        out["r"] = bot._await_claim({"approval_id": aid}, first)

    waiter = threading.Thread(target=go, daemon=True)
    waiter.start()
    try:
        waiter.join(2)
        assert not waiter.is_alive(), "_await_claim followed the claim chain unbounded"
        done, takeover = out["r"]
        assert done is False and takeover is not None
        assert bot._inflight_claims[aid] is takeover
    finally:
        stop.set()
        t.join(2)


def test_wait_media_total_budget_bounds_all_jobs():
    """wait_media's budget is shared across jobs: three stuck downloads end
    in ~the budget, not 3x the per-job timeout."""
    turn = _turn(None)
    gate = threading.Event()
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    try:
        turn.media_jobs = [ex.submit(gate.wait) for _ in range(3)]
        t0 = time.monotonic()
        turn.wait_media(timeout=0.3)
        assert time.monotonic() - t0 < 0.6
    finally:
        gate.set()
        ex.shutdown(wait=True)


def test_send_media_failure_releases_claim_for_retry(env):
    """A failed download/send must not poison the claim: the next path
    (background/finish) can send the same file, and success then dedupes."""
    r = {"path": "/tmp/x.png", "byte_len": len(b"FILE:/tmp/x.png"), "mime": "image/png"}
    env.s.download_error = True
    assert env.bot.send_media(OWNER, None, 1, r) is True
    assert any("无法下载" in (t or "") for t in env.tg.texts())
    assert env.bot.media_sent(OWNER, None, 1, r) is False
    env.s.download_error = False
    assert env.bot.send_media(OWNER, None, 1, r) is True
    assert len(env.tg.docs) == 1
    assert env.bot.media_sent(OWNER, None, 1, r) is True
    assert env.bot.send_media(OWNER, None, 1, r) is False
    assert len(env.tg.docs) == 1


def test_check_background_watermark_advances_only_after_send(env):
    """A failed background send must not advance the watermark past the
    undelivered reply: the next check re-forwards it exactly once."""
    env.s.add(None, "message.assistant", "late reply")
    env.bot.set_watermark(None, 100)
    calls = {"n": 0}
    orig = env.tg.call

    def flaky(method, _http_timeout=None, _retries=None, **params):
        if method == "sendMessage":
            calls["n"] += 1
            if calls["n"] == 1:
                raise TelegramError(method, 500, "boom")
        return orig(method, _http_timeout, _retries, **params)

    env.tg.call = flaky
    with pytest.raises(TelegramError):
        env.bot.check_background(None)
    assert env.bot.watermark(None) == 100
    env.bot.check_background(None)
    assert env.bot.watermark(None) == 101
    assert sum(1 for t in env.tg.texts() if "late reply" in (t or "")) == 1


def test_monitor_scoped_progress_and_watchdog():
    """sessions.updated/tasks.updated never count as progress; a scoped
    turn signal does. 60s without scoped progress ends the subscribe so
    the monitor resubscribes and catches up from history."""
    calls = []

    class Stub:
        def check_background(self, sid, limit=15):
            calls.append((sid, limit))

        def flush_watch(self):
            pass

        def on_pending(self, pend):
            pass

        def watch_event(self, ev):
            pass

    mon = tgbot.Monitor(Stub(), "s1")
    mon.on_record(json.dumps({"event": "sessions.updated",
                              "payload": {"session_id": "s1"}}))
    assert mon.dirty_at in (0.0, None)
    assert mon.last_progress is None
    mon.on_record(json.dumps({"event": "tasks.updated",
                              "payload": {"session_id": "s1"}}))
    assert mon.last_progress is None
    mon.on_record(_line("task.status", {"status": "running", "agent_id": "r",
                                        "root_agent_id": "r", "session_id": "s1"}))
    assert mon.last_progress is not None
    mon.last_progress = time.monotonic() - 61
    mon.dirty_at = None
    assert mon.tick() is True
    assert calls and calls[0][0] == "s1"


def test_session_busy_until_finish_turn_delivery_completes(env):
    """The monitor must not forward a turn while finish_turn is still
    delivering it: session_busy stays true until delivery returns."""
    bot = env.bot
    turn = tgbot.Turn(bot, OWNER, None, "Main")
    bot.turns[OWNER] = turn
    turn.user_seq = 100
    turn.finished = True
    seen = []

    def delivering(chat_id, msg_id, text, markup=None, stem="muse-reply"):
        seen.append(bot.session_busy(None))
        return None

    bot.deliver_reply = delivering
    bot.turn_history = lambda t: []
    bot.finish_turn(turn, {"outcome": "done", "replies": [{"text": "hi", "seq": 101}]})
    assert seen == [True]
    assert turn.delivering is False
    assert bot.session_busy(None) is False


def test_after_turn_watermark_capped_to_delivered(env):
    """after_turn must not skip events the turn did not deliver: the caller
    caps the watermark at the last delivered seq."""
    turn = tgbot.Turn(env.bot, OWNER, None, "Main")
    evs = [ev(101, "message.assistant", "reply"), ev(105, "message.assistant", "later")]
    env.bot.after_turn(turn, evs, upto=101)
    assert env.bot.watermark(None) == 101


def test_finish_turn_sends_each_reply_and_puts_question_note_last(env, caplog):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.msg_id = 500
    bot.turn_history = lambda _turn: []
    replies = [
        {"seq": 101, "text": " \n  "},
        {"seq": 102, "text": "first reply"},
        {"seq": 103, "text": "last reply"},
    ]

    with caplog.at_level("INFO", logger="muse_cli.telegram"):
        bot.finish_turn(turn, {"outcome": "needs_input", "replies": replies})

    edits = env.tg.sent("editMessageText")
    sends = env.tg.sent("sendMessage")
    assert [p["text"] for p in edits] == ["first reply"]
    assert not edits[-1].get("reply_markup")
    assert len(sends) == 1
    assert sends[0]["text"].startswith("last reply\n\n❓")
    assert sends[0].get("reply_markup", {}).get("inline_keyboard")
    assert "first reply" not in sends[0]["text"]
    assert not any(" \n  " in p["text"] for p in edits + sends)
    delivery_log = next(line for line in caplog.messages if "deliver replies" in line)
    assert "chat=1001" in delivery_log and "seqs=[102, 103]" in delivery_log
    assert "lengths=[11, 10]" in delivery_log
    assert "first reply" not in delivery_log and "last reply" not in delivery_log


def test_extra_reply_documents_get_unique_stems(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.msg_id = 500
    bot.turn_history = lambda _turn: []
    names = []
    monkeypatch.setattr(tgbot, "needs_document", lambda _text: True)
    monkeypatch.setattr(bot, "send_doc_or_text",
                        lambda _chat, name, _text, **_kw: names.append(name))

    bot.finish_turn(turn, {"outcome": "done", "replies": [
        {"seq": 101, "text": "first"}, {"seq": 102, "text": "second"},
    ]})

    assert names == ["muse-reply-100.txt", "muse-reply-100-extra-1.txt"]


def test_deliver_interleaved_keeps_adjacent_replies_separate_and_media_order(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.msg_id = 500
    media = {"path": "late.png", "byte_len": 1, "mime": "image/png"}
    markup = {"inline_keyboard": [[{"text": "answer", "callback_data": "a"}]]}
    events = []
    deliver_reply = bot.deliver_reply
    send_md = bot.send_md

    def record_reply(chat_id, msg_id, text, markup=None, stem="muse-reply"):
        events.append(("reply", msg_id, text, markup))
        return deliver_reply(chat_id, msg_id, text, markup, stem)

    def record_send(chat_id, text, markup=None, **kwargs):
        events.append(("reply", None, text, markup))
        return send_md(chat_id, text, markup, **kwargs)

    monkeypatch.setattr(bot, "deliver_reply", record_reply)
    monkeypatch.setattr(bot, "send_md", record_send)
    monkeypatch.setattr(bot, "send_media", lambda _chat, _sid, seq, _r, **_kw:
                        events.append(("media", seq)))
    bot.deliver_interleaved(
        turn,
        [{"seq": 100, "text": " \n "}, {"seq": 101, "text": "first"},
         {"seq": 102, "text": "second"},
         {"seq": 104, "text": "third"}],
        [(103, media)], ["status note"], markup, "muse-reply-100")

    assert [(e[0], e[1]) for e in events] == [
        ("reply", 500), ("reply", None), ("media", 103), ("reply", None)]
    assert [e[2] for e in events if e[0] == "reply"] == [
        "first", "second", "third\n\nstatus note"]
    assert events[0][3] is None and events[1][3] is None
    assert events[-1][3] == markup


def test_finish_split_splits_group_and_orders_late_media(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.live_order = ["sandbox://live.png"]
    turn.bubbles = [501]
    turn.msg_id = 502
    live = {"path": "sandbox://live.png", "byte_len": 1, "mime": "image/png"}
    late = {"path": "sandbox://late.png", "byte_len": 1, "mime": "image/png"}
    evs = [
        {"seq": 103, "event_name": "delta.presentation", "payload": {"resources": [live]}},
        {"seq": 102, "event_name": "delta.presentation", "payload": {"resources": [late]}},
    ]
    events = []
    deliver_reply = bot.deliver_reply
    send_md = bot.send_md

    def record_reply(chat_id, msg_id, text, markup=None, stem="muse-reply"):
        events.append(("reply", msg_id, text))
        bot.send_md = send_md   # deliver_reply(None) sends via send_md; count once
        try:
            return deliver_reply(chat_id, msg_id, text, markup, stem)
        finally:
            bot.send_md = record_send

    def record_send(chat_id, text, markup=None, **kwargs):
        events.append(("reply", None, text))
        return send_md(chat_id, text, markup, **kwargs)

    monkeypatch.setattr(bot, "deliver_reply", record_reply)
    monkeypatch.setattr(bot, "send_md", record_send)
    monkeypatch.setattr(bot, "send_media", lambda _chat, _sid, seq, _r, **_kw:
                        events.append(("media", seq)))
    bot.finish_split(turn, {"replies": [
        {"seq": 101, "text": "group first"}, {"seq": 103, "text": "group extra"},
        {"seq": 105, "text": "after late media"},
    ]}, evs, [], None)

    assert events == [
        ("reply", 501, "group first"), ("media", 102),
        ("reply", None, "group extra"), ("reply", 502, "after late media"),
    ]


def test_finish_split_carries_replies_past_missing_bubble(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.live_order = ["sandbox://live-1.png", "sandbox://live-2.png"]
    turn.bubbles = [None, 503]
    turn.msg_id = 504
    resources = [
        {"path": "sandbox://live-1.png", "byte_len": 1, "mime": "image/png"},
        {"path": "sandbox://live-2.png", "byte_len": 1, "mime": "image/png"},
    ]
    evs = [{"seq": seq, "event_name": "delta.presentation", "payload": {"resources": [r]}}
           for seq, r in zip((102, 104), resources)]
    events = []
    deliver_reply = bot.deliver_reply
    send_md = bot.send_md

    def record_reply(chat_id, msg_id, text, markup=None, stem="muse-reply"):
        events.append((msg_id, text))
        bot.send_md = send_md   # deliver_reply(None) sends via send_md; count once
        try:
            return deliver_reply(chat_id, msg_id, text, markup, stem)
        finally:
            bot.send_md = record_send

    def record_send(chat_id, text, markup=None, **kwargs):
        events.append((None, text))
        return send_md(chat_id, text, markup, **kwargs)

    monkeypatch.setattr(bot, "deliver_reply", record_reply)
    monkeypatch.setattr(bot, "send_md", record_send)
    bot.finish_split(turn, {"replies": [
        {"seq": 101, "text": "carried first"}, {"seq": 103, "text": "carried extra"},
    ]}, evs, [], None)

    assert events == [(503, "carried first"), (None, "carried extra")]


def test_finish_turn_delivery_lock_is_per_chat(env, monkeypatch):
    bot = env.bot
    first = _turn(bot)
    same_chat = _turn(bot)
    other_chat = tgbot.Turn(bot, OWNER + 1, None, "Other")
    first_started = threading.Event()
    release_first = threading.Event()
    same_started = threading.Event()
    other_finished = threading.Event()
    same_finished = threading.Event()

    def deliver(turn, _res):
        if turn is first:
            first_started.set()
            assert release_first.wait(2)
        elif turn is same_chat:
            same_finished.set()
        else:
            other_finished.set()

    monkeypatch.setattr(bot, "_finish_turn", deliver)
    first_thread = threading.Thread(target=bot.finish_turn, args=(first, {}))
    first_thread.start()
    try:
        assert first_started.wait(1)

        def finish_same_chat():
            same_started.set()
            bot.finish_turn(same_chat, {})

        same_thread = threading.Thread(target=finish_same_chat)
        same_thread.start()
        assert same_started.wait(1)
        other_thread = threading.Thread(target=bot.finish_turn, args=(other_chat, {}))
        other_thread.start()
        assert other_finished.wait(1)
        assert not same_finished.wait(0.05)
        release_first.set()
        assert same_finished.wait(1)
        for thread in (same_thread, other_thread):
            thread.join(1)
            assert not thread.is_alive()
    finally:
        release_first.set()
        first_thread.join(1)
        assert not first_thread.is_alive()


def test_finish_turn_delivery_failure_does_not_advance_watermark(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.msg_id = 500
    bot.turn_history = lambda _turn: []
    bot.set_watermark(None, 100)

    def fail_delivery(*_args, **_kwargs):
        raise TelegramError("sendMessage", 500, "boom")

    monkeypatch.setattr(bot, "deliver_reply", fail_delivery)
    with pytest.raises(TelegramError):
        bot.finish_turn(turn, {"outcome": "done", "replies": [
            {"seq": 101, "text": "reply"},
        ]})

    assert bot.watermark(None) == 100


def test_tgapi_pool_post_is_bounded(monkeypatch):
    """A hung Bot API worker thread cannot hang the caller forever:
    _post returns (TimeoutError) within its HTTP timeout + grace."""
    monkeypatch.setattr(tgapi, "_POST_GRACE", 0.2)
    api = TelegramAPI(TOKEN)
    monkeypatch.setattr(api, "_post_now",
                        lambda method, timeout, **kw: time.sleep(20))
    t0 = time.monotonic()
    with pytest.raises(concurrent.futures.TimeoutError):
        api.call("sendMessage", _http_timeout=1, chat_id=1, text="x")
    assert time.monotonic() - t0 < 5
