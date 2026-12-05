"""End-to-end checks of the new contract: replies are permanent messages.

Every assertion here looks at sendMessage: nothing is edited except the
status bubble, which is deleted when the turn ends."""

import json

from test_telegram import env, home, msg, press, ts   # noqa: F401  (fixtures reused)

OWNER = 1001


def _bodies(tg):
    out = []
    for p in tg.sent("sendMessage"):
        text = p.get("text") or ""
        if text.startswith("⏳") or text.startswith("⌛"):
            continue
        out.append(text)
    return out


def test_reply_is_a_new_message_and_the_status_is_deleted(env):
    env.bot.handle_update(msg("reply with pong"))
    assert _bodies(env.tg) == ["pong"]
    assert env.tg.sent("deleteMessage")          # the status bubble went away
    assert not env.bot.statuses.get(OWNER)


def test_html_parse_error_falls_back_to_plain(env):
    env.s.reply = "**bold** reply"
    env.tg.html_fails = 1
    env.bot.handle_update(msg("hi"))
    sends = env.tg.sent("sendMessage")
    plain = [p for p in sends if p.get("text") == "bold reply"]
    assert plain and "parse_mode" not in plain[-1]


def test_huge_reply_still_becomes_a_document(env):
    env.s.reply = "start\n```python\n" + "print(1)\n" * 600 + "```"
    env.bot.handle_update(msg("long"))
    assert env.tg.docs, "no document sent"
    assert env.tg.docs[-1]["name"].endswith((".md", ".txt"))
    assert b"print(1)" in env.tg.docs[-1]["data"]


def test_widget_buttons_ride_on_the_reply_message(env):
    env.s.reply = "Which one?\n\n[[hatch_widget:w1]]"
    env.s.reply_extra = {"widgets": [{"widget_id": "w1", "kind": "option",
                                      "data": {"options": ["Alpha", "Beta"]}, "state": {}}]}
    env.bot.handle_update(msg("pick"))
    assert set(env.tg.buttons()) == {"Alpha", "Beta"}

    env.s.reply, env.s.reply_extra = "ok, Beta", {}
    press(env, "Beta")
    texts = env.tg.texts()
    assert "ok, Beta" in texts
    assert set(env.tg.buttons()) >= {"Alpha", "Beta"}   # the old buttons stay usable


def test_stop_delivers_its_notice_as_a_message(env):
    def script(sid):
        return [ts("running"),
                json.dumps({"event": "delta.text_append",
                            "payload": {"message_id": "x", "text": "counting 1 2"}}),
                lambda: env.bot.handle_update(msg("/stop")),
                ts("cancelled")]
    env.s.script = script
    env.bot.handle_update(msg("count to 100"))
    assert env.s.cancels == [{}]
    assert any("⏹ 已停止。" in (t or "") for t in _bodies(env.tg))


def test_only_one_status_is_live_at_a_time_and_status_is_cleaned(env):
    env.bot.handle_update(msg("reply with pong"))
    active, max_active = set(), 0
    next_id = 1
    for method, params in env.tg.calls:
        if method == "sendMessage":
            if (params.get("text") or "").startswith(("⏳", "⌛")):
                active.add(next_id)
            else:
                assert not active             # a reply never lands below the status
            next_id += 1
        elif method == "deleteMessage":
            active.discard(params.get("message_id"))
        max_active = max(max_active, len(active))
    assert max_active == 1
    assert not active
    assert env.tg.sent("deleteMessage")          # deleted when the turn ended
    assert not env.bot.statuses.get(OWNER)
