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
    monkeypatch.setattr(tgbot, "PREVIEW_MIN_INTERVAL", 0)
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


def test_later_turn_does_not_redeliver_a_completed_reply(env):
    bot = env.bot
    bot.turn_history = lambda _turn: []
    first = _turn(bot)
    first.session_id = "same-session"
    first.user_seq = 100
    bot.finish_turn(first, {"outcome": "done", "replies": [
        {"seq": 101, "text": "R1 from the first turn"},
    ]})
    assert bot.ledger_sent("same-session", 101, chat_id=OWNER)

    second = _turn(bot)
    second.session_id = "same-session"
    second.user_seq = 102
    before = len(env.tg.calls)
    bot.finish_turn(second, {"outcome": "done", "replies": [
        {"seq": 101, "text": "R1 from the first turn"},
        {"seq": 103, "text": "R2 from the second turn"},
    ]})

    delivered = [params.get("text", "") for method, params in env.tg.calls[before:]
                 if method in ("sendMessage", "editMessageText")]
    assert not any("R1 from the first turn" in text for text in delivered)
    assert sum("R2 from the second turn" in text for text in delivered) == 1
    assert bot.ledger_sent("same-session", 103, chat_id=OWNER)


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
    env.bot.finish_split(turn, res["replies"], evs, [], None)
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


def test_background_media_job_does_not_block_text_delivery(env):
    bot = tgbot.Bot(env.tg, muse=tgbot.Muse(connector=env.s.connect), sync=False)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocked_media():
        entered.set()
        assert release.wait(5)
        finished.set()

    bot._queue_media_job(OWNER, blocked_media)
    try:
        assert entered.wait(1)
        bot.send(OWNER, "text remains responsive", html=False)
        assert "text remains responsive" in env.tg.texts()
    finally:
        release.set()
    assert finished.wait(1)


def test_send_media_failure_releases_claim_for_retry(env):
    """A failed download/send must not poison the claim: the next path
    (background/finish) can send the same file, and success then dedupes."""
    r = {"path": "/tmp/x.png", "byte_len": len(b"FILE:/tmp/x.png"), "mime": "image/png"}
    env.s.download_error = True
    assert env.bot.send_media(OWNER, None, 1, r) is True
    assert any("无法下载" in (t or "") for t in env.tg.texts())
    notices = sum("无法下载" in (t or "") for t in env.tg.texts())
    assert env.bot.send_media(OWNER, None, 1, r) is True
    assert sum("无法下载" in (t or "") for t in env.tg.texts()) == notices == 1
    assert env.bot.media_sent(OWNER, None, 1, r) is False
    env.s.download_error = False
    assert env.bot.send_media(OWNER, None, 1, r) is True
    assert len(env.tg.docs) == 1
    assert env.bot.media_sent(OWNER, None, 1, r) is True
    assert env.bot.send_media(OWNER, None, 1, r) is False
    assert len(env.tg.docs) == 1


def test_check_background_ledger_records_only_success_and_retries(env):
    """A failed background send is not recorded; the next check retries it."""
    env.s.add(None, "message.assistant", "late reply")
    env.bot.seed_ledger(None, 100)
    seq = env.s.seq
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
    assert not env.bot.ledger_sent(None, seq, chat_id=OWNER)
    env.bot.check_background(None)
    assert env.bot.ledger_sent(None, seq, chat_id=OWNER)
    assert sum(1 for t in env.tg.texts() if "late reply" in (t or "")) == 1


def test_background_no_reply_scan_does_not_swallow_later_message(env):
    env.bot.seed_ledger(None, 100)
    history = [{"seq": 101, "event_name": "tool.call", "payload": {"display_text": "work"}}]
    env.bot.muse.history = lambda *_args, **_kwargs: list(history)
    env.bot.check_background(None)
    assert not env.bot.ledger_sent(None, 101, chat_id=OWNER)

    history[:] = [ev(101, "message.assistant", "appeared after scan")]
    env.bot.check_background(None)
    assert env.bot.ledger_sent(None, 101, chat_id=OWNER)
    assert sum("appeared after scan" in (text or "") for text in env.tg.texts()) == 1


def test_legacy_watermark_migrates_to_timestamped_ledger(env):
    bot = env.bot
    now = bot.clock()
    bot.clock = lambda: now
    bot.state["watermarks"] = {bot.profile: {tgbot.MAIN: 100}}
    bot.migrate_legacy_ledger()
    entry = bot.state["sent_ledger"][bot.profile][tgbot.MAIN]
    assert entry["legacy_through"] == 100
    assert entry["legacy_sent_at"] == bot.clock()
    assert bot.ledger_sent(None, 100, chat_id=OWNER)
    bot.prune_ledger(now=bot.clock() + 8 * 24 * 60 * 60)
    assert bot.ledger_sent(None, 100, chat_id=OWNER)


def test_legacy_watermark_migration_does_not_reforward_history(env):
    bot = env.bot
    bot.state["watermarks"] = {bot.profile: {tgbot.MAIN: 100}}
    bot.migrate_legacy_ledger()
    bot.muse.history = lambda *_args, **_kwargs: [
        ev(90, "message.assistant", "old reply"),
        ev(100, "message.assistant", "last old reply"),
    ]
    bot.check_background(None)
    assert not env.tg.sent("sendMessage")


def test_sent_ledger_prunes_entries_older_than_seven_days(env):
    bot = env.bot
    now = bot.clock()
    bot.mark_ledger_sent(None, 101, chat_id=OWNER, sent_at=now - 8 * 24 * 60 * 60)
    bot.mark_ledger_sent(None, 102, chat_id=OWNER, sent_at=now)
    bot.prune_ledger(now=now)
    assert not bot.ledger_sent(None, 101, chat_id=OWNER)
    assert bot.ledger_sent(None, 102, chat_id=OWNER)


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

    def delivering(chat_id, msg_id, text, markup=None, stem="muse-reply", **_kw):
        seen.append(bot.session_busy(None))
        return None

    bot.deliver_reply = delivering
    bot.turn_history = lambda t: []
    bot.finish_turn(turn, {"outcome": "done", "replies": [{"text": "hi", "seq": 101}]})
    assert seen == [True]
    assert turn.delivering is False
    assert bot.session_busy(None) is False


def test_after_turn_ledger_marks_only_replies_actually_delivered(env):
    turn = tgbot.Turn(env.bot, OWNER, None, "Main")
    turn.user_seq = 100
    evs = [ev(101, "message.assistant", "reply"), ev(105, "message.assistant", "later")]
    env.bot.after_turn(turn, evs, upto=101, delivered_seqs=[101])
    assert env.bot.ledger_sent(None, 101, chat_id=OWNER)
    assert not env.bot.ledger_sent(None, 105, chat_id=OWNER)


def test_status_edit_failure_retries_without_streaming_reply_text(env, monkeypatch, caplog):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.status = "Checking invite page"
    turn.parts["m1"] = "latest reply"
    turn.dirty = True
    calls = []

    def fail_once(_chat, _msg, text, **_kw):
        calls.append(text)
        if len(calls) == 1:
            raise TelegramError("editMessageText", 500, "temporary failure")

    monkeypatch.setattr(env.bot, "edit_plain", fail_once)
    with caplog.at_level("WARNING", logger="muse_cli.telegram"):
        turn.maybe_edit(force=True)
        assert turn.dirty is True
        assert turn.status_shown == "⏳ Working…"
        assert turn.last_edit == 0
        turn.maybe_edit(force=True)

    assert len(calls) == 2
    assert all("Checking invite page" in text and "latest reply" not in text for text in calls)
    assert turn.dirty is False
    assert turn.status_shown == calls[-1]
    assert all(p["message_id"] == status_id for p in env.tg.sent("editMessageText"))
    assert env.tg.sent("sendMessage")[0]["text"] == "⏳ Working…"
    assert any("status preview edit failed" in message for message in caplog.messages)


def test_only_status_is_edited_as_reply_text_changes(env):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.status = "Checking invite page"
    turn.parts["m1"] = "The invite is valid."
    turn.dirty = True

    turn.maybe_edit(force=True)
    assert len(env.tg.sent("editMessageText")) == 1
    assert env.tg.sent("editMessageText")[0]["message_id"] == status_id
    assert "Checking invite page" in env.tg.sent("editMessageText")[0]["text"]
    assert "The invite is valid." not in env.tg.sent("editMessageText")[0]["text"]
    assert [p["text"] for p in env.tg.sent("sendMessage")] == ["⏳ Working…"]

    turn.status = "Opening the destination"
    turn.parts["m1"] = "The invite is valid. Welcome!"
    turn.dirty = True
    turn.maybe_edit(force=True)
    edits = env.tg.sent("editMessageText")
    assert [p["message_id"] for p in edits] == [status_id, status_id]
    assert "Opening the destination" in edits[-1]["text"]
    assert "The invite is valid. Welcome!" not in edits[-1]["text"]
    assert [p["text"] for p in env.tg.sent("sendMessage")] == ["⏳ Working…"]


def test_finish_turn_deletes_status_before_final_reply_delivery(env):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.user_seq = 100
    env.bot.turn_history = lambda _turn: []

    env.bot.finish_turn(turn, {"outcome": "done", "replies": [
        {"seq": 101, "text": "The final answer."},
    ]})

    methods = [method for method, _params in env.tg.calls]
    delete_index = methods.index("deleteMessage")
    delivery_index = next(i for i, (method, params) in enumerate(env.tg.calls)
                          if method == "sendMessage" and params.get("text") == "The final answer.")
    assert delete_index < delivery_index
    assert env.tg.calls[delete_index][1]["message_id"] == status_id


def test_status_delete_failure_uses_fallback_and_warns(env, monkeypatch, caplog):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.user_seq = 100
    env.bot.turn_history = lambda _turn: []
    original = env.tg.call

    def fail_delete(method, _http_timeout=None, _retries=None, **params):
        if method == "deleteMessage":
            raise TelegramError(method, 400, "cannot delete")
        return original(method, _http_timeout, _retries, **params)

    monkeypatch.setattr(env.tg, "call", fail_delete)
    with caplog.at_level("WARNING", logger="muse_cli.telegram"):
        env.bot.finish_turn(turn, {"outcome": "done", "replies": [
            {"seq": 101, "text": "The final answer."},
        ]})

    fallback = [p for p in env.tg.sent("editMessageText")
                if p.get("message_id") == status_id]
    assert fallback[-1]["text"] == "⬆️"
    assert any("status delete failed" in message for message in caplog.messages)


def test_turn_error_cleans_status_after_body_error_delivery(env):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")

    env.bot._turn_error(turn, "Muse could not finish this turn.")

    methods = [method for method, _params in env.tg.calls]
    delete_index = methods.index("deleteMessage")
    send_index = next(i for i, (method, params) in enumerate(env.tg.calls)
                      if method == "sendMessage" and params.get("text") == "Muse could not finish this turn.")
    assert delete_index < send_index
    assert env.tg.calls[delete_index][1]["message_id"] == status_id
    assert status_id not in env.tg.messages


def test_status_is_cleaned_even_if_final_delivery_raises(env, monkeypatch):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")

    def fail(_turn, _result):
        raise RuntimeError("delivery failed")

    monkeypatch.setattr(env.bot, "_finish_turn", fail)
    with pytest.raises(RuntimeError, match="delivery failed"):
        env.bot.finish_turn(turn, {"outcome": "done", "replies": []})

    assert env.tg.sent("deleteMessage")[-1]["message_id"] == status_id
    assert not turn.delivering


def test_live_media_moves_status_without_streaming_a_body_preview(env, monkeypatch):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.parts["m1"] = "Before the image"
    turn.status = "Generating image"
    monkeypatch.setattr(env.bot, "media_sent", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(env.bot, "send_media", lambda *_args, **_kwargs: None)

    env.bot._send_live(turn, {"path": "image.png"}, None, 101)

    assert turn.status_msg_id != status_id
    assert env.bot.status_owner(turn)["id"] == turn.status_msg_id
    assert env.tg.sent("deleteMessage")[0]["message_id"] == status_id
    assert not env.tg.sent("editMessageText")
    assert [p["text"] for p in env.tg.sent("sendMessage")] == [
        "⏳ Working…", turn.status_shown]
    assert "Before the image" not in turn.status_shown


def test_status_edit_retries_after_transient_failures(env, monkeypatch, caplog):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.status = "Still working"
    turn.parts["m1"] = "latest reply"
    turn.dirty = True
    calls = []
    original = env.bot.edit_plain

    def fail_twice(chat, msg, text, **kw):
        calls.append(text)
        if len(calls) < 3:
            raise TelegramError("editMessageText", 500, "temporary failure")
        return original(chat, msg, text, **kw)

    monkeypatch.setattr(env.bot, "edit_plain", fail_twice)
    with caplog.at_level("WARNING", logger="muse_cli.telegram"):
        for _ in range(3):
            turn.dirty = True
            turn.maybe_edit(force=True)

    assert len(calls) == 3
    assert env.bot.status_owner(turn)["id"] == status_id
    assert all("Still working" in text and "latest reply" not in text for text in calls)
    assert any("status preview edit failed" in message for message in caplog.messages)


def test_unavailable_status_does_not_create_a_reply_preview(env, monkeypatch, caplog):
    turn = _turn(env.bot)
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Working…")
    turn.status = "Still working"
    turn.parts["m1"] = "latest reply"
    turn.dirty = True

    def gone(_chat, _msg, _text, **_kw):
        raise TelegramError("editMessageText", 400, "Bad Request: message to edit not found")

    monkeypatch.setattr(env.bot, "edit_plain", gone)
    with caplog.at_level("WARNING", logger="muse_cli.telegram"):
        turn.maybe_edit(force=True)
    assert env.bot.status_owner(turn)["id"] == status_id
    assert [p["text"] for p in env.tg.sent("sendMessage")] == ["⏳ Working…"]
    assert any("status preview edit failed" in message for message in caplog.messages)


def test_status_elapsed_time_continues_without_a_body_bubble(env, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(env.bot, "clock", lambda: now[0])
    turn = tgbot.Turn(env.bot, OWNER, None, "Main")
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Starting…")
    turn.status = "Generating image"
    turn.parts["m1"] = "after the photo"
    turn.dirty = True

    turn.maybe_edit(force=True)
    now[0] += 3
    turn.dirty = True
    turn.maybe_edit(force=True)

    status_edit = [p for p in env.tg.sent("editMessageText")
                   if p["message_id"] == status_id][-1]
    assert "3s" in status_edit["text"]
    assert env.tg.sent("editMessageText")[-1]["message_id"] == status_id
    assert [p["text"] for p in env.tg.sent("sendMessage")] == ["⏳ Starting…"]
    assert "after the photo" not in status_edit["text"]


def test_preview_edits_keep_250ms_minimum(env, monkeypatch):
    monkeypatch.setattr(tgbot, "PREVIEW_MIN_INTERVAL", 0.25)
    now = [100.0]
    monkeypatch.setattr(env.bot, "clock", lambda: now[0])
    turn = tgbot.Turn(env.bot, OWNER, None, "Main")
    turn.bot = env.bot
    status_id = env.bot.status_create(turn, "⏳ Starting…")
    turn.status = "First status"
    turn.parts["m1"] = "first"
    turn.dirty = True
    turn.maybe_edit(force=True)
    assert len(env.tg.sent("editMessageText")) == 1

    turn.status = "Second status"
    turn.parts["m1"] = "second"
    turn.dirty = True
    now[0] += 0.249
    turn.maybe_edit()
    assert len(env.tg.sent("editMessageText")) == 1
    now[0] += 0.001
    turn.maybe_edit()
    assert len(env.tg.sent("editMessageText")) == 2
    assert {p["message_id"] for p in env.tg.sent("editMessageText")} == {status_id}
    assert [p["text"] for p in env.tg.sent("sendMessage")] == ["⏳ Starting…"]


def test_skippable_chunk_failure_does_not_abort_later_chunks(env):
    orig = env.tg.call
    calls = []

    def fail_first(method, _http_timeout=None, _retries=None, **params):
        if method == "sendMessage":
            calls.append(params["text"])
            if len(calls) == 1:
                raise TelegramError(method, 403, "Forbidden: bot was blocked by the user")
        return orig(method, _http_timeout, _retries, **params)

    env.tg.call = fail_first
    text = "a" * 4000 + "TAIL"
    with pytest.raises(TelegramError):
        env.bot.send(OWNER, text, html=False)
    assert len(calls) > 1
    assert any("TAIL" in part for part in calls[1:])


def test_same_sequence_chunk_is_not_resent(env):
    ledger = {"profile": env.bot.profile, "session_id": None, "seq": 501, "chat_id": OWNER}
    text = "chunk one\n\n" + "x" * 4000
    env.bot.send_md(OWNER, text, _ledger=ledger)
    before = len(env.tg.sent("sendMessage"))
    env.bot.send_md(OWNER, text, _ledger=ledger)
    assert len(env.tg.sent("sendMessage")) == before


def test_final_reply_retry_skips_successful_ledger_chunks(env):
    text = "x" * (tgapi.CHUNK + 100)
    ledger = {"profile": env.bot.profile, "session_id": None, "seq": 601}
    original = env.tg.call
    attempts = []

    def fail_first_page(method, _http_timeout=None, _retries=None, **params):
        if method == "sendMessage":
            attempts.append(params["text"])
            if len(attempts) == 2:
                raise TelegramError(method, 500, "temporary failure")
        return original(method, _http_timeout, _retries, **params)

    env.tg.call = fail_first_page
    with pytest.raises(TelegramError):
        env.bot.deliver_reply(OWNER, text, _ledger=ledger)
    assert env.bot.ledger_sent(None, 601, chat_id=OWNER, chunk=0)
    assert not env.bot.ledger_sent(None, 601, chat_id=OWNER, chunk=1)

    env.bot.deliver_reply(OWNER, text, _ledger=ledger)
    assert len(attempts) == 3
    assert env.bot.ledger_sent(None, 601, chat_id=OWNER, chunk=1)
    assert env.bot.ledger_sent(None, 601, chat_id=OWNER)


def test_finish_turn_sends_each_reply_and_puts_question_note_last(env, caplog):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    bot.turn_history = lambda _turn: []
    replies = [
        {"seq": 101, "text": " \n  "},
        {"seq": 102, "text": "first reply"},
        {"seq": 103, "text": "last reply"},
    ]

    with caplog.at_level("INFO", logger="muse_cli.telegram"):
        bot.finish_turn(turn, {"outcome": "needs_input", "replies": replies})

    sends = env.tg.sent("sendMessage")
    assert [p["text"] for p in sends] == [
        "first reply",
        "last reply\n\n❓ Muse 需要你回答。可以点选答案，也可以直接发消息。",
    ]
    assert not any(p.get("reply_markup") for p in sends[:-1])
    assert sends[-1].get("reply_markup", {}).get("inline_keyboard")
    assert not env.tg.sent("editMessageText")
    assert not any(" \n  " in p["text"] for p in sends)
    delivery_log = next(line for line in caplog.messages if "deliver replies" in line)
    assert "chat=1001" in delivery_log and "seqs=[102, 103]" in delivery_log
    assert "lengths=[11, 10]" in delivery_log
    assert "first reply" not in delivery_log and "last reply" not in delivery_log


def test_extra_reply_documents_get_unique_stems(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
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
    media = {"path": "late.png", "byte_len": 1, "mime": "image/png"}
    markup = {"inline_keyboard": [[{"text": "answer", "callback_data": "a"}]]}
    events = []
    monkeypatch.setattr(bot, "send_md", lambda _chat, text, markup=None, **_kwargs:
                        events.append(("reply", text, markup)))
    monkeypatch.setattr(bot, "send_media", lambda _chat, _sid, seq, _r, **_kw:
                        events.append(("media", seq)))
    bot.deliver_interleaved(
        turn,
        [{"seq": 100, "text": " \n "}, {"seq": 101, "text": "first"},
         {"seq": 102, "text": "second"},
         {"seq": 104, "text": "third"}],
        [(103, media)], ["status note"], markup, "muse-reply-100")

    assert [(e[0], e[1]) for e in events] == [
        ("reply", "first"), ("reply", "second"), ("media", 103),
        ("reply", "third\n\nstatus note")]
    assert events[0][2] is None and events[1][2] is None
    assert events[-1][2] == markup


def test_finish_split_sends_replies_and_late_media_in_sequence(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.live_order = ["sandbox://live.png"]
    live = {"path": "sandbox://live.png", "byte_len": 1, "mime": "image/png"}
    late = {"path": "sandbox://late.png", "byte_len": 1, "mime": "image/png"}
    evs = [
        {"seq": 103, "event_name": "delta.presentation", "payload": {"resources": [live]}},
        {"seq": 102, "event_name": "delta.presentation", "payload": {"resources": [late]}},
    ]
    events = []
    def record_send(_chat, text, _markup=None, **_kwargs):
        events.append(("reply", text))

    monkeypatch.setattr(bot, "send_md", record_send)
    monkeypatch.setattr(bot, "send_media", lambda _chat, _sid, seq, _r, **_kw:
                        events.append(("media", seq)))
    monkeypatch.setattr(bot, "media_sent", lambda _chat, _sid, _seq, resource, _profile=None,
                        turn_seq=None: resource["path"] == live["path"])
    bot.finish_split(turn, [
        {"seq": 101, "text": "group first"}, {"seq": 103, "text": "group extra"},
        {"seq": 105, "text": "after late media"},
    ], evs, [], None)

    assert events == [
        ("reply", "group first"), ("media", 102),
        ("reply", "group extra"), ("reply", "after late media"),
    ]


def test_finish_split_keeps_all_replies_after_live_media(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    turn.live_order = ["sandbox://live-1.png", "sandbox://live-2.png"]
    resources = [
        {"path": "sandbox://live-1.png", "byte_len": 1, "mime": "image/png"},
        {"path": "sandbox://live-2.png", "byte_len": 1, "mime": "image/png"},
    ]
    evs = [{"seq": seq, "event_name": "delta.presentation", "payload": {"resources": [r]}}
           for seq, r in zip((102, 104), resources)]
    events = []
    monkeypatch.setattr(bot, "send_md", lambda _chat, text, _markup=None, **_kwargs:
                        events.append(("reply", text)))
    monkeypatch.setattr(bot, "media_sent", lambda *_args, **_kwargs: True)
    bot.finish_split(turn, [
        {"seq": 101, "text": "carried first"}, {"seq": 103, "text": "carried extra"},
    ], evs, [], None)

    assert events == [("reply", "carried first"), ("reply", "carried extra")]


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


def test_finish_turn_delivery_failure_does_not_record_reply_in_ledger(env, monkeypatch):
    bot = env.bot
    turn = _turn(bot)
    turn.user_seq = 100
    bot.turn_history = lambda _turn: []
    bot.seed_ledger(None, 100)

    def fail_delivery(*_args, **_kwargs):
        raise TelegramError("sendMessage", 500, "boom")

    monkeypatch.setattr(bot, "deliver_reply", fail_delivery)
    with pytest.raises(TelegramError):
        bot.finish_turn(turn, {"outcome": "done", "replies": [
            {"seq": 101, "text": "reply"},
        ]})

    assert not bot.ledger_sent(None, 101, chat_id=OWNER)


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


def test_background_statusless_text_delivers_after_grace(env):
    """Text out but payload.status never flips: after grace, deliver once."""
    env.bot.seed_ledger(None, 100)
    history = [ev(101, "message.assistant", "status lag reply", status=None)]
    env.bot.muse.history = lambda *_a, **_k: list(history)
    now = [1000.0]
    env.bot.clock = lambda: now[0]
    env.bot.check_background(None)
    assert not any("status lag reply" in (t or "") for t in env.tg.texts())
    now[0] += tgbot.STATUS_GRACE + 1
    env.bot.check_background(None)
    assert sum("status lag reply" in (t or "") for t in env.tg.texts()) == 1
    env.bot.check_background(None)
    assert sum("status lag reply" in (t or "") for t in env.tg.texts()) == 1


def test_monitor_idle_recheck_without_events(env, monkeypatch):
    """No scoped event after turn end: tick still rechecks history periodically."""
    calls = []
    monkeypatch.setattr(env.bot, "check_background",
                        lambda sid, limit=15: calls.append((sid, limit)))
    m = tgbot.Monitor(env.bot, None)
    m.dirty_at = None
    m.last_progress = time.monotonic()
    m.last_check = time.monotonic() - tgbot.MONITOR_RECHECK - 1
    assert m.tick() is False
    assert calls == [(None, 60)]


def test_background_sweep_all_sessions_skips_busy(env, monkeypatch):
    """Independent sweep: every session, limit 120, busy ones skipped."""
    env.bot.set_chat(OWNER, "s1", "分支")
    calls = []
    monkeypatch.setattr(env.bot, "check_background",
                        lambda sid, limit=15: calls.append((sid, limit)))
    monkeypatch.setattr(env.bot, "session_busy", lambda sid: sid == "s1")
    env.bot.sweep_background_once()
    assert calls == [(None, 120)]


def test_background_sweep_backfills_between_turns(env):
    """A reply appearing after its turn ended is sent by the sweep, once."""
    env.bot.seed_ledger(None, 100)
    history = [ev(101, "message.assistant", "between turns", status="completed")]
    env.bot.muse.history = lambda *_a, **_k: list(history)
    env.bot.sweep_background_once()
    env.bot.sweep_background_once()
    assert sum("between turns" in (t or "") for t in env.tg.texts()) == 1


def test_concurrent_background_checks_send_reply_once(env):
    """Monitor and sweep checks for one session must not both pass the
    ledger check and deliver the same backfilled reply."""
    env.bot.seed_ledger(None, 100)
    history = [ev(101, "message.assistant", "concurrent reply", status="completed")]
    env.bot.muse.history = lambda *_a, **_k: list(history)
    orig = env.tg.call
    entered = []
    entered_lock = threading.Lock()
    both_entered = threading.Event()

    def slow_send(method, _http_timeout=None, _retries=None, **params):
        if method == "sendMessage" and "concurrent reply" in (params.get("text") or ""):
            with entered_lock:
                entered.append(1)
                if len(entered) == 2:
                    both_entered.set()
            # Pre-fix, the second check reaches here too. Post-fix it is
            # serialized behind the first, so this wait simply times out.
            both_entered.wait(0.5)
        return orig(method, _http_timeout, _retries, **params)

    env.tg.call = slow_send
    threads = [threading.Thread(target=env.bot.check_background, args=(None,))
               for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads)
    assert sum("concurrent reply" in (t or "") for t in env.tg.texts()) == 1


def test_background_sweeper_timer_runs_without_events(env, monkeypatch):
    calls = []
    monkeypatch.setattr(env.bot, "sweep_background_once",
                        lambda: calls.append(1))
    env.bot.background_sweep_interval = 0.01
    stop = threading.Event()
    thread = threading.Thread(target=env.bot._background_sweep_loop,
                              args=(stop,), daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(2)
    assert calls


def test_background_delivers_a_between_turns_proactive_push(env):
    """A self-referential completed push that no turn was running for still goes
    out (seq 9076/9085/9140 were lost between turns)."""
    env.bot.seed_ledger(None, 100)
    push = ev(101, "message.assistant", "DSH 又超时了，GPT 已修好 zh.15。")
    push["reply_to_message_id"] = "exec-1"
    push["payload"]["reply_to_message_id"] = "exec-1"
    push["payload"]["metadata"] = {"root_message_execution_id": "exec-1"}
    env.bot.muse.history = lambda *_a, **_k: [push]

    env.bot.check_background(None)
    assert sum("DSH 又超时了" in (t or "") for t in env.tg.texts()) == 1

    env.bot.check_background(None)      # the ledger keeps it a one-off
    assert sum("DSH 又超时了" in (t or "") for t in env.tg.texts()) == 1
