"""Delivery redesign: permanent replies + one status bubble per chat.

The user's rule: a reply is a new message that is never edited afterwards;
the only message that keeps changing is the status, which always sits last.
An interjection deletes the status; the next reply puts it back at the bottom.
"""
import json
import time
import types

import pytest

from muse_cli.telegram import tgbot
from test_telegram import FakeTelegram, Server, ev

OWNER = 1001
TOKEN = "123456:" + "A" * 35


@pytest.fixture
def home(tmp_path, monkeypatch):
    from muse_cli import cli
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(cli.PROFILE_ENV, raising=False)
    cli.activate_profile(cli.DEFAULT_PROFILE)
    cli.ensure_config_dir()
    tgbot.write_private_json(tgbot.config_path(), {"token": TOKEN, "owner_id": OWNER,
                                                   "allowed_user_ids": [OWNER]})
    return tmp_path


@pytest.fixture
def env(home):
    tg = FakeTelegram()
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=Server().connect), sync=True)
    bot.edit_interval = 0
    return types.SimpleNamespace(bot=bot, tg=tg)


def _turn(bot, user_seq=100):
    turn = tgbot.Turn(bot, OWNER, None, "Main")
    turn.user_seq = user_seq
    turn.profile = None
    bot.inflight_turns.append(turn)
    return turn


def _line(name, payload):
    return json.dumps({"event": name, "payload": payload})


def test_status_is_the_only_edited_message(env):
    turn = _turn(env.bot)
    env.bot.status_create(turn, "⏳ 处理中…")
    env.tg.calls.clear()

    turn.on_event(_line("delta.text_append", {"message_id": "m1", "text": "半句话"}))
    turn.dirty = True
    turn.maybe_edit(force=True)

    assert [p.get("text") for p in env.tg.sent("sendMessage")] == []   # no streamed body bubble
    edits = env.tg.sent("editMessageText")
    assert len(edits) == 1
    assert edits[0]["message_id"] in env.tg.messages or edits[0]["message_id"] == 1
    assert "半句话" not in edits[0]["text"]      # the status never carries the reply text


def test_finished_message_is_a_new_message_and_status_moves_down(env):
    turn = _turn(env.bot)
    status_id = env.bot.status_create(turn, "⏳ 处理中…")
    env.tg.calls.clear()

    turn.on_event(_line("delta.message_done",
                        {"message_id": "m1", "content": "好了，已推 main。"}))

    sent = env.tg.sent("sendMessage")
    texts = [p.get("text") for p in sent]
    assert texts[0] == "好了，已推 main。"
    assert texts[1].startswith("⏳ Muse 正在处理… · ")   # the recreated status, now last
    # the reply was deleted-then-recreated around, so the status is the last message
    assert env.tg.sent("deleteMessage")[0]["message_id"] == status_id
    assert env.tg.sent("editMessageText") == []      # the reply is never touched again


def test_same_message_done_twice_is_sent_once(env):
    turn = _turn(env.bot)
    env.bot.status_create(turn, "⏳ 处理中…")
    env.tg.calls.clear()

    line = _line("delta.message_done", {"message_id": "m1", "content": "一句话"})
    turn.on_event(line)
    turn.on_event(line)

    texts = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert texts.count("一句话") == 1


def test_live_reply_marks_the_ledger(env):
    turn = _turn(env.bot)
    env.bot.status_create(turn, "⏳ 处理中…")
    env.bot.send_live_reply(turn, "message_id:m1", "好了", {"chat_event_seq": 4242})
    assert env.bot.ledger_sent(None, 4242, chat_id=OWNER) is True


def test_turn_end_sweeps_the_reply_the_wait_result_missed(env):
    """The 8327 case: a reply lands after the wait snapshot; still delivered."""
    turn = _turn(env.bot, user_seq=8318)
    env.bot.turn_history = lambda t: [ev(8320, "message.assistant", "好，正在合并。"),
                                      ev(8322, "message.assistant", "还没，约 5 分钟。"),
                                      ev(8327, "message.assistant", "好了，已推 main。")]
    env.bot.mark_ledger_sent(None, 8320, chat_id=OWNER, complete=True)
    turn.live_texts.append("还没，约 5 分钟。")      # already sent live

    pending = env.bot._pending_replies(turn, {"replies": []})
    assert [r["seq"] for r in pending] == [8327]


def test_pending_replies_skips_what_the_ledger_has(env):
    turn = _turn(env.bot, user_seq=10)
    env.bot.turn_history = lambda t: [ev(11, "message.assistant", "一句"), ev(12, "message.assistant", "两句")]
    env.bot.mark_ledger_sent(None, 11, chat_id=OWNER, complete=True)
    assert [r["seq"] for r in env.bot._pending_replies(turn)] == [12]


def test_interjection_drops_the_status(env):
    turn = _turn(env.bot)
    env.bot.status_create(turn, "⏳ 处理中…")
    env.tg.calls.clear()
    env.bot._start_turn_job = lambda chat_id, job: None    # no real Muse turn in this test
    env.bot.enqueue(OWNER, ("text", "好了没", time.time()))
    assert env.bot.statuses == {}
    assert "⏳ 处理中…" not in [p.get("text") for p in env.tg.sent("sendMessage")]


def test_turn_end_status_handover_to_a_running_interjection(env):
    first = _turn(env.bot)
    second = _turn(env.bot, user_seq=200)
    env.bot.status_create(first, "⏳ 第一轮…")
    env.bot.statuses[OWNER]["turn"] = second          # the interjection took the bubble

    env.bot._cleanup_turn_status(first)
    assert env.bot.statuses[OWNER]["turn"] is second
    assert env.bot.statuses[OWNER]["id"] != first.status_msg_id


def test_older_turn_reply_recreates_the_newest_turn_status(env):
    first = _turn(env.bot, user_seq=100)
    second = _turn(env.bot, user_seq=200)
    second.status = "⏳ 第二轮…"
    env.bot.status_create(second, "⏳ 第二轮…")
    old_status = env.bot.status_owner(second)["id"]
    env.tg.calls.clear()

    env.bot.send_live_reply(first, "message_id:old", "第一轮的回复", {"chat_event_seq": 150})

    sent = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert sent[0] == "第一轮的回复"
    assert sent[1].startswith("⏳ 第二轮… · ")
    assert env.tg.sent("deleteMessage")[0]["message_id"] == old_status
    current = env.bot.status_owner(second)
    assert current is not None and current["id"] != old_status


def test_resume_turn_registers_its_status_for_live_delivery(env, monkeypatch):
    def follow(turn, _after_seq, require_running):
        assert require_running is False
        initial = env.bot.status_owner(turn)
        assert initial is not None
        initial_id = initial["id"]

        env.bot.send_live_reply(turn, "message_id:resume", "Resumed answer.",
                                {"chat_event_seq": 901})

        current = env.bot.status_owner(turn)
        assert current is not None and current["id"] != initial_id
        turn.finished = True
        env.bot._cleanup_turn_status(turn)

    monkeypatch.setattr(env.bot, "_follow", follow)
    env.bot.resume_turn(OWNER, None, "Main", 900)

    sent = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert sent[0] == "⏳ Muse 正在继续处理…"
    assert sent[1] == "Resumed answer."
    assert sent[2].startswith("⏳ Muse 正在处理… · ")
    assert len(env.tg.sent("deleteMessage")) == 2
    assert not env.bot.statuses.get(OWNER)


def test_interjection_reply_is_not_delivered_by_the_earlier_turn(env):
    """Two turns run at once; Muse's reply to the second must go out once."""
    first = _turn(env.bot, user_seq=8318)
    env.bot.last_user_seq[OWNER] = 8318
    first.on_event(_line("delta.text_append", {"message_id": "a1", "text": "正在合并"}))
    env.bot.last_user_seq[OWNER] = 8321                 # the user interjected
    second = _turn(env.bot, user_seq=8321)
    env.bot.status_create(second, "⏳ 处理中…")
    env.tg.calls.clear()

    line = _line("delta.message_done", {"message_id": "b1", "content": "还没，约 5 分钟。",
                                        "chat_event_seq": 8322})
    first.on_event(line)      # the old turn sees the same broadcast
    second.on_event(line)

    texts = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert texts.count("还没，约 5 分钟。") == 1


def test_message_started_before_the_interjection_stays_with_its_turn(env):
    first = _turn(env.bot, user_seq=8318)
    env.bot.last_user_seq[OWNER] = 8318
    first.on_event(_line("delta.text_append", {"message_id": "a1", "text": "好，上游"}))
    env.bot.last_user_seq[OWNER] = 8321                 # interjection arrives mid-stream
    env.tg.calls.clear()

    first.on_event(_line("delta.message_done", {"message_id": "a1", "content": "好，上游落后 39 个提交"}))
    texts = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert "好，上游落后 39 个提交" in texts


def test_ticker_delivers_a_finished_reply_without_a_done_event(env):
    """Muse's stream has no 'message done' record: history completion is enough."""
    from test_telegram import ev
    turn = _turn(env.bot, user_seq=8329)
    env.bot.status_create(turn, "⏳ 处理中…")
    env.tg.calls.clear()
    events = [ev(8329, "message.user", "好像失败了"),
              ev(8331, "message.assistant", "找到嫌疑了：正则把 gemini.google.com 排除了。")]
    env.bot.deliver_completed(turn, events)
    texts = [p.get("text") for p in env.tg.sent("sendMessage")]
    assert texts[0].startswith("找到嫌疑了")
    assert env.bot.ledger_sent(None, 8331, chat_id=OWNER)

    env.bot.deliver_completed(turn, events)          # a second poll sends nothing
    assert [p.get("text") for p in env.tg.sent("sendMessage")].count(texts[0]) == 1


def test_second_status_never_orphans_the_first(env):
    first = _turn(env.bot)
    first_id = env.bot.status_create(first, "⏳ 第一轮…")
    second = _turn(env.bot, user_seq=300)
    env.tg.calls.clear()

    env.bot.status_create(second, "⏳ 第二轮…")
    assert env.tg.sent("deleteMessage")[0]["message_id"] == first_id
    assert first_id not in env.tg.messages
    assert env.bot.statuses[OWNER]["turn"] is second


def test_reply_from_an_old_turn_keeps_the_newest_turns_status(env):
    first = _turn(env.bot, user_seq=100)
    second = _turn(env.bot, user_seq=200)
    env.bot.status_create(second, "⏳ 新的…")
    env.tg.calls.clear()

    env.bot.send_live_reply(first, "seq:1", "旧轮的一句话", {"chat_event_seq": 101})
    owner = env.bot.statuses[OWNER]["turn"]
    assert owner is second                    # the old turn does not steal the bubble
    assert [p.get("text") for p in env.tg.sent("sendMessage")][0] == "旧轮的一句话"


def test_turn_end_sends_nothing_when_everything_went_out_live(env):
    turn = _turn(env.bot, user_seq=900)
    env.bot.turn_history = lambda t: [ev(901, "message.assistant", "已经发过的回复")]
    env.bot.mark_ledger_sent(None, 901, chat_id=OWNER, complete=True)
    env.tg.calls.clear()

    env.bot._finish_turn(turn, {"outcome": "done", "replies": []})
    assert env.tg.sent("sendMessage") == []      # no 「（没有回复正文）」 noise
