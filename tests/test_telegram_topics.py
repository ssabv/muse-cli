import os
import threading
from types import SimpleNamespace

import pytest

from muse_cli.telegram import tgbot
from muse_cli.telegram.tgapi import TelegramAPI, TelegramError
from test_telegram import OWNER, TOKEN, FakeTelegram, env, home, msg, topic_msg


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
def test_private_topic_resolution_fails_closed(fields, expected):
    assert tgbot.resolve_private_topic_thread_id(fields) == expected


def test_non_private_topic_payload_is_not_resolved():
    assert tgbot.resolve_private_topic_thread_id({
        "is_topic_message": True, "message_thread_id": 42,
        "chat": {"type": "supergroup"},
    }) is None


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
    state = env.bot.chat_state(OWNER, 42)
    assert state["session_id"]
    assert state["title"] == "first message"
    assert all(key in state for key in ("created_at", "updated_at"))
    assert os.stat(tgbot.state_path(env.bot.home)).st_mode & 0o777 == 0o600
    env.bot.handle_update(topic_msg("second message"))
    assert env.s.sent_texts == [(state["session_id"], "first message"),
                                (state["session_id"], "second message")]
    assert sum(call[0] == "session.start" for call in env.s.calls) == 1
    bot = tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=env.s.connect),
                    home=env.bot.home, sync=True)
    assert bot.chat_state(OWNER)["session_id"] is None
    assert bot.chat_state(OWNER, 42)["session_id"] == state["session_id"]


def test_topics_and_profiles_are_isolated_by_full_route(env, monkeypatch):
    env.bot.conf["allowed_user_ids"].append(2002)
    env.bot.handle_update(topic_msg("A", thread_id=42))
    env.bot.handle_update(topic_msg("B", thread_id=43))
    env.bot.handle_update(topic_msg("C", thread_id=42, user=2002))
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
    env.bot.handle_update(topic_msg("try this"))
    assert not env.s.sent_texts
    assert "请稍后重试" in env.tg.sent()[-1]["text"]
    assert env.tg.sent()[-1]["message_thread_id"] == 42
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None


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
    assert env.bot.chat_state(OWNER, 42)["session_id"]
    env.bot.handle_update(msg("/topic clear 42"))
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    assert "已解除话题映射" in env.tg.sent()[-1]["text"]


def test_topic_callback_and_background_reply_keep_thread(env):
    env.bot.handle_update(topic_msg("first"))
    sid = env.bot.chat_state(OWNER, 42)["session_id"]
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
def test_topic_service_updates_are_consumed_and_persisted(env, service, detail, status, title):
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


def test_recorded_topic_title_is_used_for_first_side_session(env):
    env.bot.handle_update(msg(None, message_thread_id=42,
                              forum_topic_created={"name": "Planning"}))
    env.bot.handle_update(topic_msg("please plan"))
    assert env.s.sessions[-1]["title"] == "Planning"
    assert env.bot.chat_state(OWNER, 42)["title"] == "Planning"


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
