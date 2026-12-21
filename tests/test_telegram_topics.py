import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from muse_cli.telegram import tgbot
from muse_cli.telegram.tgapi import TelegramAPI, TelegramError
from test_telegram import (APPROVAL, OWNER, TOKEN, FakeTelegram, _wait_until, env, home, msg,
                           press, snapshot, topic_msg)


@pytest.fixture(autouse=True)
def _enable_private_topics(monkeypatch):
    monkeypatch.setenv("MUSE_TG_TOPICS", "1")


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, None),
    ({"message_thread_id": 42}, None),
    ({"is_topic_message": False, "message_thread_id": 42}, None),
    ({"is_topic_message": None, "message_thread_id": 42}, None),
    ({"is_topic_message": True, "message_thread_id": 1}, None),
    ({"is_topic_message": True, "message_thread_id": 0}, None),
    ({"is_topic_message": True, "message_thread_id": -7}, None),
    ({"is_topic_message": True, "message_thread_id": "42"}, None),
    ({"is_topic_message": True, "message_thread_id": True}, None),
    ({"is_topic_message": True, "message_thread_id": 42}, 42),
])
def test_private_topic_resolution_fails_closed(fields, expected, monkeypatch):
    monkeypatch.setenv("MUSE_TG_TOPICS", "1")
    assert tgbot.resolve_private_topic_thread_id(fields) == expected


def test_non_private_topic_payload_is_not_resolved(monkeypatch):
    monkeypatch.setenv("MUSE_TG_TOPICS", "1")
    assert tgbot.resolve_private_topic_thread_id({
        "is_topic_message": True, "message_thread_id": 42,
        "chat": {"type": "supergroup"},
    }) is None


def test_private_topics_are_disabled_without_environment_or_saved_setting(monkeypatch):
    monkeypatch.delenv("MUSE_TG_TOPICS", raising=False)
    if hasattr(tgbot, "_topics_override"):
        monkeypatch.setattr(tgbot, "_topics_override", None)

    assert tgbot.private_topics_enabled() is False


def test_topics_setting_is_isolated_between_bot_instances(env, monkeypatch):
    monkeypatch.delenv("MUSE_TG_TOPICS", raising=False)
    if hasattr(tgbot, "_topics_override"):
        monkeypatch.setattr(tgbot, "_topics_override", None)
    env.bot.state.pop("private_topics", None)
    env.bot.save_state()
    other = tgbot.Bot(FakeTelegram(), muse=env.bot.muse, home=env.bot.home, sync=True)

    env.bot.cmd_topics(OWNER, "on")
    other.cmd_topics(OWNER, "status")

    assert "关闭" in other.api.sent()[-1]["text"]


def test_saved_topics_setting_overrides_environment(env, monkeypatch):
    monkeypatch.setenv("MUSE_TG_TOPICS", "1")
    env.bot.cmd_topics(OWNER, "off")
    bot = tgbot.Bot(FakeTelegram(), muse=env.bot.muse, home=env.bot.home, sync=True)
    if hasattr(tgbot, "_topics_override"):
        monkeypatch.setattr(tgbot, "_topics_override", None)

    bot.cmd_topics(OWNER, "status")

    assert "关闭" in bot.api.sent()[-1]["text"]


def test_settings_panel_shows_effective_topics_setting(env):
    env.bot.handle_update(msg("/menu"))
    press(env, "⚙️ 设置")

    assert "🧵 私聊话题 · 开" in env.tg.buttons()


def test_general_always_uses_main_even_with_legacy_chat_mapping(env):
    env.bot.state["chats"].setdefault(env.bot.profile, {})[str(OWNER)] = {
        "session_id": "legacy-side", "title": "old branch"}
    env.bot.handle_update(msg("main message", message_thread_id=1))
    assert env.bot.chat_state(OWNER)["session_id"] is None
    assert env.bot.chat_state(OWNER, 1)["session_id"] is None
    assert env.s.sent_texts == [(None, "main message")]
    assert not any(method == "session.start" for method, _body, _path in env.s.calls)
    assert all("message_thread_id" not in params
               for params in env.tg.sent("sendMessage"))


def test_side_topic_creates_once_reuses_and_survives_restart(env):
    env.bot.handle_update(topic_msg("first message"))
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    assert env.s.sent_texts == [(None, "first message")]
    env.bot.handle_update(topic_msg("/new first message"))
    state = env.bot.chat_state(OWNER, 42)
    assert state["session_id"]
    assert state["title"] == "first message"
    assert all(key in state for key in ("created_at", "updated_at"))
    assert os.stat(tgbot.state_path(env.bot.home)).st_mode & 0o777 == 0o600
    env.bot.handle_update(topic_msg("second message"))
    assert env.s.sent_texts == [(None, "first message"), (state["session_id"], "second message")]
    assert sum(call[0] == "session.start" for call in env.s.calls) == 1
    bot = tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=env.s.connect),
                    home=env.bot.home, sync=True)
    assert bot.chat_state(OWNER)["session_id"] is None
    assert bot.chat_state(OWNER, 42)["session_id"] == state["session_id"]


def test_topics_and_profiles_are_isolated_by_full_route(env, monkeypatch):
    env.bot.conf["allowed_user_ids"].append(2002)
    env.bot.handle_update(topic_msg("/new A", thread_id=42))
    env.bot.handle_update(topic_msg("/new B", thread_id=43))
    env.bot.handle_update(topic_msg("/new C", thread_id=42, user=2002))
    first = env.bot.chat_state(OWNER, 42)["session_id"]
    second = env.bot.chat_state(OWNER, 43)["session_id"]
    other_chat = env.bot.chat_state(2002, 42)["session_id"]
    assert len({first, second, other_chat}) == 3
    monkeypatch.setattr(tgbot.backend, "active_profile", lambda: "work")
    profile_session = env.bot.ensure_topic_session(OWNER, 42, "profile work")["session_id"]
    assert profile_session not in {first, second, other_chat}
    assert env.bot.state["topic_chats"]["work"][str(OWNER)]["42"]["session_id"] == profile_session


def test_concurrent_first_messages_create_only_one_session(env, monkeypatch):
    original = tgbot.backend.session_start
    calls = []
    lock = threading.Lock()

    def slow_start(gateway, title):
        with lock:
            calls.append(title)
        return original(gateway, title)

    monkeypatch.setattr(tgbot.backend, "session_start", slow_start)
    barrier = threading.Barrier(5)
    results = []

    def create():
        barrier.wait()
        results.append(env.bot.ensure_topic_session(OWNER, 42, "concurrent")["session_id"])

    threads = [threading.Thread(target=create) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert len(results) == 5 and len(set(results)) == 1
    assert calls == ["concurrent"]


def test_topic_session_start_failure_reports_in_original_topic(env, monkeypatch):
    def fail(*_args):
        raise RuntimeError("gateway unavailable")

    monkeypatch.setattr(tgbot.backend, "session_start", fail)
    env.bot.handle_update(topic_msg("/new try this"))
    assert not env.s.sent_texts
    assert "请稍后重试" in env.tg.sent()[-1]["text"]
    assert env.tg.sent()[-1]["message_thread_id"] == 42
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    assert not env.bot.state.get("topic_chats", {}).get(env.bot.profile, {}).get(str(OWNER), {})


def test_topic_commands_run_without_starting_a_session_on_auth_failure(env, monkeypatch):
    def unavailable(_cfg):
        raise tgbot.AuthError("auth unavailable")

    def unexpected_topic_start(*_args, **_kwargs):
        pytest.fail("command tried to create a topic session")

    env.bot.muse.reset()
    env.bot.muse.connector = unavailable
    monkeypatch.setattr(env.bot, "ensure_topic_session", unexpected_topic_start)
    monkeypatch.setattr(tgbot.backend, "session_start", unexpected_topic_start)

    cases = [
        ("/login", "请在 5 分钟内发送"),
        ("/menu", "Muse 管理面板"),
        ("/help", "Telegram 上的 Muse"),
        ("/start", "直接发消息即可与 Muse 聊天"),
        ("/status", "登录已过期"),
        ("/stop", "尚未绑定 Muse 会话"),
        ("/cancel", "已退出登录流程"),
    ]
    for command, expected in cases:
        env.bot.handle_update(topic_msg(command, thread_id=73))
        assert expected in env.tg.sent()[-1]["text"]
        assert env.tg.sent()[-1]["message_thread_id"] == 73

    assert not env.bot.state.get("topic_chats", {}).get(env.bot.profile, {}).get(str(OWNER), {})


def test_unbound_topic_session_commands_never_fall_back_to_general(env, monkeypatch):
    def unexpected_task_lookup(*_args, **_kwargs):
        pytest.fail("unbound topic status queried the General turn")

    monkeypatch.setattr(tgbot.backend, "task_state", unexpected_task_lookup)
    before = len(env.s.calls)
    env.bot.handle_update(topic_msg("/history", thread_id=76))
    assert "尚未绑定 Muse 会话" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(topic_msg("/files", thread_id=76))
    assert "尚未绑定 Muse 会话" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(topic_msg("/status", thread_id=76))
    assert "此侧边话题尚未绑定 Muse 会话" in env.tg.sent()[-1]["text"]
    assert not any(method == "chat.history" for method, _body, _path in env.s.calls[before:])


def test_new_topic_service_metadata_is_not_persisted_for_local_commands(env):
    env.bot.handle_update(msg(None, message_thread_id=75,
                              forum_topic_created={"name": "/menu"}))
    assert env.bot.chat_state(OWNER, 75)["telegram_title"] == "/menu"
    assert not env.bot.state.get("topic_chats", {}).get(env.bot.profile, {}).get(str(OWNER), {})

    env.bot.handle_update(topic_msg("/menu", thread_id=75))
    env.bot.handle_update(topic_msg("/login", thread_id=75))

    assert not env.bot.state.get("topic_chats", {}).get(env.bot.profile, {}).get(str(OWNER), {})
    assert env.bot.chat_state(OWNER, 75)["session_id"] is None


def test_chat_state_discards_expired_pending_topic_metadata(env):
    thread_id = 77
    marker = env.bot._topic_marker(OWNER, thread_id)
    env.bot.pending_topics[marker] = {
        "session_id": None,
        "title": "Expired title",
        "telegram_title": "Expired title",
        "status": "closed",
        "created_at": env.bot.clock() - tgbot.PENDING_TOPIC_TTL - 10,
        "updated_at": env.bot.clock() - tgbot.PENDING_TOPIC_TTL - 10,
    }

    state = env.bot.chat_state(OWNER, thread_id)

    assert state["title"] == f"话题 {thread_id}"
    assert "telegram_title" not in state and "status" not in state
    assert marker not in env.bot.pending_topics


def test_ensure_topic_session_does_not_reuse_expired_pending_title_or_status(env):
    thread_id = 78
    marker = env.bot._topic_marker(OWNER, thread_id)
    env.bot.pending_topics[marker] = {
        "session_id": None,
        "title": "Expired title",
        "telegram_title": "Expired title",
        "status": "closed",
        "created_at": env.bot.clock() - tgbot.PENDING_TOPIC_TTL - 10,
        "updated_at": env.bot.clock() - tgbot.PENDING_TOPIC_TTL - 10,
    }

    state = env.bot.ensure_topic_session(OWNER, thread_id, "Fresh first message")

    assert state["title"] == "Fresh first message"
    assert state["title"] != "Expired title"
    assert state["status"] == "open"
    assert marker not in env.bot.pending_topics


def test_bot_reload_prunes_legacy_command_only_topic_entries(env):
    entries = env.bot.state.setdefault("topic_chats", {}).setdefault(env.bot.profile, {})
    entries[str(OWNER)] = {
        "26891": {"session_id": None, "title": "/menu", "telegram_title": "/menu"},
        "26894": {"session_id": None, "title": "/login", "telegram_title": "/login"},
        "26897": {"session_id": None, "title": "ordinary topic", "telegram_title": "ordinary topic"},
        "26900": {"session_id": "real-session", "title": "/menu", "telegram_title": "/menu"},
        "26903": {"session_id": None, "title": "/new", "telegram_title": "/new"},
    }
    env.bot.save_state()

    reloaded = tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=env.s.connect),
                         home=env.bot.home, sync=True)

    topics = reloaded.state["topic_chats"][reloaded.profile][str(OWNER)]
    assert "26891" not in topics and "26894" not in topics and "26903" not in topics
    assert topics["26897"]["title"] == "ordinary topic"
    assert topics["26900"]["session_id"] == "real-session"


def test_all_registered_commands_dispatch_before_implicit_topic_start(env, monkeypatch):
    def unexpected_topic_start(*_args, **_kwargs):
        pytest.fail("slash command tried to create a topic session")

    monkeypatch.setattr(env.bot, "ensure_topic_session", unexpected_topic_start)
    monkeypatch.setattr(tgbot.backend, "session_start", unexpected_topic_start)
    names = sorted(name[4:] for name in dir(env.bot)
                   if name.startswith("cmd_") and name != "cmd_new")
    dispatched = []
    for name in names:
        monkeypatch.setattr(env.bot, f"cmd_{name}",
                            lambda *_args, _name=name, **_kwargs: dispatched.append(_name))
        env.bot.handle_update(topic_msg(f"/{name}", thread_id=74))
    assert dispatched == names


def test_topic_state_write_failure_never_routes_to_main(env, monkeypatch):
    monkeypatch.setattr(env.bot, "save_state", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(RuntimeError, match="创建失败"):
        env.bot.ensure_topic_session(OWNER, 42, "disk test")
    assert env.bot.chat_state(OWNER)["session_id"] is None
    sid = env.bot.chat_state(OWNER, 42)["session_id"]
    assert sid
    monkeypatch.setattr(env.bot, "save_state", lambda: None)
    assert env.bot.ensure_topic_session(OWNER, 42, "retry")["session_id"] == sid
    assert sum(call[0] == "session.start" for call in env.s.calls) == 1


def test_general_new_is_fixed_and_topic_new_rebinds(env):
    env.bot.handle_update(msg("/new not allowed"))
    assert not any(call[0] == "session.start" for call in env.s.calls)
    assert "General 固定为主对话" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(topic_msg("/new first"))
    first = env.bot.chat_state(OWNER, 42)["session_id"]
    env.bot.handle_update(topic_msg("/new second"))
    second = env.bot.chat_state(OWNER, 42)["session_id"]
    assert first != second
    assert env.bot.chat_state(OWNER)["session_id"] is None


def test_general_can_unbind_a_recorded_topic_mapping(env):
    env.bot.ensure_topic_session(OWNER, 42, "mapped")
    env.bot.remember_main_chat(OWNER)
    assert env.bot.chat_state(OWNER, 42)["session_id"]
    env.bot.handle_update(msg("/topic clear 42"))
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    assert env.bot.session_routes(None) == [(OWNER, None, "主对话（General）")]
    assert "已解除话题映射" in env.tg.sent()[-1]["text"]


def test_non_owner_main_dm_is_tracked_for_background_approval_and_watch(env):
    user_id = 2002
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.handle_update(msg("/help", user=user_id))
    assert env.bot.session_routes(None) == [(user_id, None, "主对话（General）")]
    assert env.bot.state["dm_chats"][env.bot.profile][str(user_id)]

    env.bot.seed_ledger(None, 100)
    env.s.add(None, "message.assistant", "Main background reply")
    env.bot.check_background(None)
    sent = env.tg.sent("sendMessage")[-1]
    assert sent["chat_id"] == user_id and "message_thread_id" not in sent
    assert "Main background reply" in sent["text"]

    env.bot.state["auto_approve"] = False
    env.bot.on_pending([APPROVAL], user_id, None)
    approval = env.tg.sent("sendMessage")[-1]
    assert approval["chat_id"] == user_id and "Share info" in approval["text"]

    env.bot.state["watch"] = True
    env.bot.watch_event({"event": "delta.tool_start", "payload": {"tool_name": "builder"}},
                        user_id, None)
    env.bot.flush_watch(force=True)
    watch = env.tg.sent("sendMessage")[-1]
    assert watch["chat_id"] == user_id and "builder" in watch["text"]


def test_removed_allowlist_dm_routes_are_filtered_after_bot_reload(env):
    user_id = 2002
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.handle_update(msg("main route", user=user_id))
    env.bot.handle_update(topic_msg("/new side route", user=user_id))
    env.bot.handle_update(topic_msg("side route", user=user_id))
    side_session = env.bot.chat_state(user_id, 42)["session_id"]
    assert side_session

    config = dict(env.bot.conf)
    config["allowed_user_ids"] = [OWNER]
    tgbot.write_private_json(tgbot.config_path(env.bot.home), config)
    api = FakeTelegram()
    reloaded = tgbot.Bot(api, muse=tgbot.Muse(connector=env.s.connect),
                         home=env.bot.home, sync=True)
    assert all(chat_id != user_id for chat_id, _thread, _title in reloaded.session_routes(None))
    assert reloaded.session_routes(side_session) == []

    reloaded.seed_ledger(None, max(e["seq"] for e in env.s.events[None]))
    env.s.add(None, "message.assistant", "removed Main reply")
    reloaded.check_background(None)
    reloaded.seed_ledger(side_session, max(e["seq"] for e in env.s.events[side_session]))
    env.s.add(side_session, "message.assistant", "removed side reply")
    reloaded.check_background(side_session)

    reloaded.state["auto_approve"] = False
    tgbot.Monitor(reloaded, None).on_record(snapshot(APPROVAL))
    reloaded.state["watch"] = True
    tgbot.Monitor(reloaded, side_session).on_record(
        json.dumps({"event": "delta.tool_start",
                    "payload": {"tool_name": "removed-user-tool"}}))
    assert not any(item.get("chat_id") == user_id for item in api.sent())


def test_flush_watch_drops_cached_updates_after_allowlist_revocation(env):
    user_id = 2002
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.state["watch"] = True
    env.bot.watch_event({"event": "delta.tool_start", "payload": {"tool_name": "queued-tool"}},
                        user_id, None)
    assert env.bot.watch_buf
    env.bot.conf["allowed_user_ids"].remove(user_id)
    env.bot.flush_watch(force=True)
    assert not env.tg.calls


def test_media_queue_drops_job_after_allowlist_revocation(env):
    user_id = 2002
    bot = tgbot.Bot(env.tg, muse=tgbot.Muse(connector=env.s.connect), home=env.bot.home,
                    sync=False)
    bot.conf["allowed_user_ids"].append(user_id)
    entered, release = threading.Event(), threading.Event()

    def block_first_job():
        entered.set()
        release.wait(2)

    bot._queue_media_job(user_id, block_first_job)
    try:
        assert entered.wait(2)
        resource = {"path": "sandbox://revoked/file.png", "byte_len": 16, "mime": "image/png"}
        bot._queue_send_media(user_id, None, 1, resource)
        bot.conf["allowed_user_ids"].remove(user_id)
        release.set()
        assert _wait_until(lambda: not bot.media_send_active, timeout=2)
        assert not env.tg.calls
    finally:
        release.set()
        bot.media_send_pool.shutdown(wait=True)


@pytest.mark.parametrize("thread_id", [None, 42])
def test_status_stop_button_cancels_only_its_route_and_clears_its_queue(env, monkeypatch,
                                                                        thread_id):
    side_session = None
    if thread_id is not None:
        env.bot.ensure_topic_session(OWNER, thread_id, "side title")
        side_session = env.bot.chat_state(OWNER, thread_id)["session_id"]
    main_turn = tgbot.Turn(env.bot, OWNER, None, "主对话（General）", None)
    side_turn = tgbot.Turn(env.bot, OWNER, side_session, "side title", 42)
    env.bot.register_turn(main_turn)
    env.bot.register_turn(side_turn)
    route_turn = main_turn if thread_id is None else side_turn
    other_turn = side_turn if thread_id is None else main_turn
    route_key = env.bot.route_key(OWNER, thread_id)
    other_key = env.bot.route_key(OWNER, other_turn.thread_id)
    env.bot.queues[route_key].append(("text", "cancel this queued item", 0))
    env.bot.queues[other_key].append(("text", "keep this other route", 0))
    cancelled = []
    monkeypatch.setattr(tgbot.backend, "cancel_turn",
                        lambda _gateway, session_id: cancelled.append(session_id)
                        or {"cancelled": True})

    env.bot.start_turn_typing(route_turn)
    action = env.tg.sent("sendChatAction")[-1]
    assert action["chat_id"] == OWNER
    if thread_id is None:
        assert "message_thread_id" not in action
    else:
        assert action["message_thread_id"] == thread_id
    env.bot.status_create(route_turn)
    status = env.tg.sent("sendMessage")[-1]
    assert "⏹ 停止" in env.tg.buttons(status.get("reply_markup"))
    if thread_id is None:
        assert "message_thread_id" not in status
    else:
        assert status["message_thread_id"] == thread_id
    route_turn.status = "Muse 已开始生成"
    route_turn.dirty = True
    route_turn.maybe_edit(force=True)
    edited = env.tg.sent("editMessageText")[-1]
    assert "⏹ 停止" in env.tg.buttons(edited.get("reply_markup"))

    press(env, "⏹ 停止", thread_id=thread_id)
    assert cancelled == [route_turn.session_id]
    assert route_turn.cancel_requested
    assert not env.bot.queues[route_key]
    assert env.bot.queues[other_key]
    assert not other_turn.cancel_requested
    env.bot.stop_turn_typing(route_turn)
    env.bot.unregister_turn(main_turn)
    env.bot.unregister_turn(side_turn)


def test_stop_callback_on_unbound_topic_does_not_create_side_session(env):
    thread_id = 47
    callback_data = env.bot.cb("stop", 1.0)
    env.tg.call("sendMessage", chat_id=OWNER, text="Running",
                message_thread_id=thread_id,
                reply_markup=tgbot.keyboard([[tgbot.button("⏹ 停止", callback_data)]]))
    before = sum(call[0] == "session.start" for call in env.s.calls)

    press(env, "⏹ 停止", thread_id=thread_id)

    assert sum(call[0] == "session.start" for call in env.s.calls) == before
    assert env.bot.chat_state(OWNER, thread_id)["session_id"] is None
    assert str(thread_id) not in env.bot.state["topic_chats"].get(env.bot.profile, {}).get(
        str(OWNER), {})


def test_revoked_user_stop_callback_cannot_recreate_unbound_side_session(env):
    user_id = 2002
    thread_id = 42
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.handle_update(topic_msg("/new create then unbind", user=user_id, thread_id=thread_id))
    assert env.bot.chat_state(user_id, thread_id)["session_id"]
    env.bot.unbind_topic_session(user_id, thread_id)
    env.bot.conf["allowed_user_ids"].remove(user_id)
    before = sum(call[0] == "session.start" for call in env.s.calls)
    callback_data = env.bot.cb("stop", 1.0)
    callback = {"update_id": 900001, "callback_query": {
        "id": "revoked-stop", "from": {"id": user_id}, "data": callback_data,
        "message": {"message_id": 1, "is_topic_message": True,
                    "message_thread_id": thread_id,
                    "chat": {"id": user_id, "type": "private"}}}}

    env.bot.handle_update(callback)
    with env.bot.route_context(user_id, thread_id):
        env.bot._run_callback(user_id, 1, "stop", (1.0,))

    assert sum(call[0] == "session.start" for call in env.s.calls) == before
    assert env.bot.chat_state(user_id, thread_id)["session_id"] is None


def test_typing_action_refreshes_while_turn_is_active_and_stops_afterward(env, monkeypatch):
    monkeypatch.setattr(tgbot, "TYPING_REFRESH", 0.01)
    bot = tgbot.Bot(env.tg, muse=tgbot.Muse(connector=env.s.connect), home=env.bot.home,
                    sync=False)
    turn = tgbot.Turn(bot, OWNER, None, "main", None)
    before = len(env.tg.sent("sendChatAction"))
    bot.start_turn_typing(turn)
    assert _wait_until(lambda: len(env.tg.sent("sendChatAction")) >= before + 2, timeout=1)
    bot.stop_turn_typing(turn)
    after = len(env.tg.sent("sendChatAction"))
    time.sleep(0.03)
    assert len(env.tg.sent("sendChatAction")) == after
    bot.media_send_pool.shutdown(wait=True)
    bot.pool.shutdown(wait=True)


def test_main_monitor_broadcasts_pending_and_watch_to_each_active_dm(env, monkeypatch):
    user_id = 2002
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.handle_update(msg("/help"))
    env.bot.handle_update(msg("/help", user=user_id))
    pending_routes, watch_routes = [], []
    monkeypatch.setattr(
        env.bot, "on_pending",
        lambda _pend, chat_id=None, thread_id=None: pending_routes.append((chat_id, thread_id)),
    )
    monkeypatch.setattr(
        env.bot, "watch_event",
        lambda _event, chat_id=None, thread_id=None: watch_routes.append((chat_id, thread_id)),
    )
    monitor = tgbot.Monitor(env.bot, None)
    monitor.on_record(snapshot(APPROVAL))
    monitor.on_record(json.dumps({"event": "delta.tool_start",
                                  "payload": {"tool_name": "builder"}}))
    expected = {(OWNER, None), (user_id, None)}
    assert set(pending_routes) == expected
    assert set(watch_routes) == expected


def test_main_monitor_auto_approval_notice_reaches_each_active_dm(env):
    user_id = 2002
    env.bot.conf["allowed_user_ids"].append(user_id)
    env.bot.handle_update(msg("/help"))
    env.bot.handle_update(msg("/help", user=user_id))
    tgbot.Monitor(env.bot, None).on_record(snapshot(APPROVAL))
    notices = [item for item in env.tg.sent() if "已自动审批" in item.get("text", "")]
    assert {item["chat_id"] for item in notices} == {OWNER, user_id}
    assert all("message_thread_id" not in item for item in notices)


def test_side_panel_close_clears_prompt_by_route_key(env):
    env.bot.handle_update(topic_msg("/new Planning"))
    env.bot.handle_update(topic_msg("/menu"))
    press(env, "💬 聊天管理", thread_id=42)
    press(env, "当前聊天设置", thread_id=42)
    press(env, "✏️ 重命名", thread_id=42)
    key = (env.bot.route_key(OWNER, 42), OWNER)
    assert key in env.bot.panel_prompts
    press(env, "🏠 主面板", thread_id=42)
    press(env, "收起面板", thread_id=42)
    assert key not in env.bot.panel_prompts


def test_topic_callback_and_background_reply_keep_thread(env):
    env.bot.handle_update(topic_msg("/new first"))
    sid = env.bot.chat_state(OWNER, 42)["session_id"]
    env.bot.handle_update(topic_msg("first"))
    assert env.s.sent_texts[-1] == (sid, "first")
    callback = {"update_id": 3, "callback_query": {
        "id": "answer", "from": {"id": OWNER},
        "data": env.bot.cb("answer", "continue"),
        "message": {"message_id": 80, "is_topic_message": True,
                    "message_thread_id": 42,
                    "chat": {"id": OWNER, "type": "private"}}}}
    env.bot.handle_update(callback)
    assert env.s.sent_texts[-1] == (sid, "continue")
    assert env.tg.sent("sendMessage")[-1]["message_thread_id"] == 42
    env.bot.seed_ledger(sid, 0)
    env.s.add(sid, "message.assistant", "async side reply")
    env.bot.check_background(sid)
    assert env.tg.sent("sendMessage")[-1]["message_thread_id"] == 42
    assert "async side reply" in env.tg.sent("sendMessage")[-1]["text"]
    path = "sandbox://side/report.png"
    env.s.add(sid, "message.assistant", "side media",
              data={"images": [{"path": path, "byte_len": len(b"FILE:" + path.encode())}]})
    env.bot.check_background(sid)
    assert env.tg.docs[-1]["message_thread_id"] == 42


def test_bot_file_sends_use_topic_but_message_edits_do_not(env):
    env.bot.send_doc(OWNER, "main.txt", b"main")
    assert "message_thread_id" not in env.tg.docs[-1]
    with env.bot.route_context(OWNER, 42):
        env.bot.send_doc(OWNER, "side.txt", b"side")
        env.bot.edit(OWNER, 5, "edited")
        turn = tgbot.Turn(env.bot, OWNER, "side-session", "Side", thread_id=42)
        env.bot.status_create(turn)
        env.bot.status_drop(OWNER, thread_id=42)
    assert env.tg.docs[-1]["message_thread_id"] == 42
    edit = env.tg.sent("editMessageText")[-1]
    assert "message_thread_id" not in edit
    status = [params for params in env.tg.sent() if params.get("text", "").startswith("⏳")][-1]
    assert status["message_thread_id"] == 42
    deletion = [params for method, params in env.tg.calls if method == "deleteMessage"][-1]
    assert "message_thread_id" not in deletion


@pytest.mark.parametrize(("service", "detail", "status", "title"), [
    ("forum_topic_created", {"name": "Created title"}, "open", "Created title"),
    ("forum_topic_edited", {"name": "Renamed"}, "open", "Renamed"),
    ("forum_topic_closed", {}, "closed", "Created title"),
    ("forum_topic_reopened", {}, "open", "Created title"),
])
def test_unbound_topic_service_updates_are_consumed_and_cached(env, service, detail, status, title):
    if service != "forum_topic_created":
        env.bot.handle_update(msg(None, message_thread_id=42,
                                  **{"forum_topic_created": {"name": "Created title"}}))
    before = len(env.s.calls)
    env.bot.handle_update(msg(None, message_thread_id=42, **{service: detail}))
    topic = env.bot.chat_state(OWNER, 42)
    assert topic["title"] == title
    assert topic["status"] == status
    assert len(env.s.calls) == before
    assert not env.tg.sent("sendMessage")
    assert not env.bot.state.get("topic_chats", {}).get(env.bot.profile, {}).get(str(OWNER), {})


def test_recorded_topic_title_is_used_for_first_side_session(env):
    env.bot.handle_update(msg(None, message_thread_id=42,
                              forum_topic_created={"name": "Planning"}))
    env.bot.handle_update(topic_msg("/new"))
    assert env.s.sessions[-1]["title"] == "Planning"
    assert env.bot.chat_state(OWNER, 42)["title"] == "Planning"


def test_deleting_side_session_reuses_telegram_topic_title(env):
    env.bot.handle_update(msg(None, message_thread_id=42,
                              forum_topic_created={"name": "Planning"}))
    env.bot.handle_update(topic_msg("/new Muse title"))
    old_session = env.bot.chat_state(OWNER, 42)["session_id"]
    env.bot.handle_update(topic_msg("/rename Renamed Muse title"))
    env.bot.handle_update(topic_msg("/delete"))
    press(env, "🗑 确认删除", thread_id=42)
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    assert env.bot.chat_state(OWNER, 42)["title"] == "Planning"
    assert env.bot.chat_state(OWNER)["title"] == "主对话（General）"
    env.bot.handle_update(topic_msg("fresh message"))
    new_session = env.bot.chat_state(OWNER, 42)["session_id"]
    assert new_session and new_session != old_session
    assert env.s.sessions[-1]["title"] == "Planning"


def test_deleting_untitled_side_session_uses_next_message_summary(env):
    env.bot.handle_update(topic_msg("/new First title"))
    env.bot.handle_update(topic_msg("/rename Renamed title"))
    env.bot.handle_update(topic_msg("/delete"))
    press(env, "🗑 确认删除", thread_id=42)
    assert env.bot.chat_state(OWNER, 42)["title"] == "话题 42"
    env.bot.handle_update(topic_msg("new summary"))
    assert env.bot.chat_state(OWNER, 42)["session_id"]
    assert env.s.sessions[-1]["title"] == "new summary"


@pytest.mark.parametrize("legacy_title", ["主聊天", "Main", "主对话（General）"])
def test_legacy_main_title_does_not_seed_new_side_session(env, legacy_title):
    topic = env.bot._topic_state(OWNER, 42, create=True)
    topic.update(session_id=None, title=legacy_title)
    env.bot.save_state()
    created = env.bot.ensure_topic_session(OWNER, 42, "fresh side summary")
    assert created["title"] == "fresh side summary"
    assert env.s.sessions[-1]["title"] == "fresh side summary"


class _Response:
    status_code = 200
    text = ""

    def __init__(self, result):
        self.result = result

    def json(self):
        return {"ok": True, "result": self.result}


class _HTTPSession:
    def __init__(self, me=None):
        self.calls = []
        self.me = me or {"has_topics_enabled": True, "has_topic_sidebar": True,
                         "allows_users_to_create_topics": True}

    def post(self, url, timeout, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, kwargs))
        return _Response(self.me if method == "getMe" else True)


def test_api_get_me_settings_and_all_outbound_thread_params():
    session = _HTTPSession()
    api = TelegramAPI(TOKEN, session=session)
    assert api.get_me()["has_topics_enabled"] is True
    api.set_my_settings(has_topics_enabled=True, allows_users_to_create_topics=True,
                        has_topic_sidebar=True)
    settings = session.calls[-1][1]["data"]
    assert settings == {"has_topics_enabled": True, "allows_users_to_create_topics": True,
                        "has_topic_sidebar": True}
    api.send_message(OWNER, "main")
    assert "message_thread_id" not in session.calls[-1][1]["data"]
    api.send_message(OWNER, "side", message_thread_id=42)
    assert session.calls[-1][1]["data"]["message_thread_id"] == 42
    api.send_chat_action(OWNER, "typing", message_thread_id=42)
    assert session.calls[-1][1]["data"]["message_thread_id"] == 42
    api.send_message_draft(OWNER, 1, "draft", message_thread_id=42)
    assert session.calls[-1][1]["data"]["message_thread_id"] == 42
    for method in (api.send_photo, api.send_document, api.send_voice, api.send_audio, api.send_video):
        method(OWNER, b"file", message_thread_id=42)
        payload = session.calls[-1][1]["data"]
        assert b"name=\"message_thread_id\"\r\n\r\n42" in payload
    assert [method for method, _ in session.calls[-5:]] == [
        "sendPhoto", "sendDocument", "sendVoice", "sendAudio", "sendVideo"]


def test_startup_topic_settings_success_and_400_degrade(env):
    class SettingsAPI(FakeTelegram):
        def __init__(self, fail=False):
            super().__init__()
            self.me = {"has_topics_enabled": False, "has_topic_sidebar": False,
                       "allows_users_to_create_topics": False}
            self.fail = fail

        def call(self, method, **params):
            self.calls.append((method, params))
            if method == "getMe":
                return dict(self.me)
            if method == "setMySettings":
                if self.fail:
                    raise TelegramError(method, 400, "unsupported settings")
                self.me.update(params)
                return True
            return super().call(method, **params)

    good = SettingsAPI()
    bot = tgbot.Bot(good, muse=env.bot.muse, home=env.bot.home, sync=True)
    status = bot.configure_private_topics(good.call("getMe"))
    assert status["configured"] is True
    assert next(params for method, params in good.calls if method == "setMySettings") == {
        "has_topics_enabled": True, "allows_users_to_create_topics": True,
        "has_topic_sidebar": True}
    bad = SettingsAPI(fail=True)
    degraded = tgbot.Bot(bad, muse=env.bot.muse, home=env.bot.home, sync=True)
    status = degraded.configure_private_topics(bad.call("getMe"))
    assert status["configured"] is False
    degraded.send(OWNER, "Main still works")
    assert bad.sent()[-1]["text"] == "Main still works"
    assert "message_thread_id" not in bad.sent()[-1]


def test_topic_settings_retries_reduced_payloads_after_400(env):
    class LayeredSettingsAPI(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.me = {"has_topics_enabled": False, "has_topic_sidebar": False,
                       "allows_users_to_create_topics": False}
            self.settings = []

        def call(self, method, **params):
            if method == "getMe":
                return dict(self.me)
            if method == "setMySettings":
                self.settings.append(dict(params))
                if "has_topic_sidebar" in params or "allows_users_to_create_topics" in params:
                    raise TelegramError(method, 400, "unsupported setting")
                self.me.update(params)
                return True
            return super().call(method, **params)

    api = LayeredSettingsAPI()
    bot = tgbot.Bot(api, muse=env.bot.muse, home=env.bot.home, sync=True)
    status = bot.configure_private_topics(api.call("getMe"))
    assert [settings for settings in api.settings] == [
        {"has_topics_enabled": True, "allows_users_to_create_topics": True,
         "has_topic_sidebar": True},
        {"has_topics_enabled": True, "allows_users_to_create_topics": True},
        {"has_topics_enabled": True},
    ]
    assert status["enabled"] is True
    assert status["sidebar"] is False
    assert status["settings_level"] == "topics_only"
    assert status["group_privacy"] == "unchanged (private-chat-only connector)"
    assert all("can_read_all_group_messages" not in settings for settings in api.settings)
