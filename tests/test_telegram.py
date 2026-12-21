"""Telegram bridge (`muse-cli telegram`): fake Telegram API + fake Muse gateway."""
import base64
import io
import json
import os
import stat
import time
import types

import pytest

from muse_cli import cli
from muse_cli.telegram import tgapi, tgbot
from muse_cli.telegram.tgapi import TelegramAPI, TelegramError

OWNER = 1001
STRANGER = 666
TOKEN = "123456:" + "A" * 35


# -- fakes ------------------------------------------------------------------------------
class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.messages = {}
        self.docs = []
        self.files = {}
        self.next_id = 1
        self.html_fails = 0          # make the next N HTML sends/edits fail to parse

    def call(self, method, _http_timeout=None, _retries=None, **params):
        self.calls.append((method, params))
        if method in ("sendMessage", "editMessageText") and params.get("parse_mode") == "HTML" \
                and self.html_fails:
            self.html_fails -= 1
            raise TelegramError(method, 400, "Bad Request: can't parse entities: unclosed tag")
        if method == "sendMessage":
            mid = self.next_id
            self.next_id += 1
            self.messages[mid] = dict(params)
            return {"message_id": mid}
        if method == "editMessageText":
            self.messages.setdefault(params["message_id"], {}).update(params)
            return True
        if method == "deleteMessage":
            self.messages.pop(params["message_id"], None)
            return True
        if method == "getMe":
            return {"id": 1, "username": "muse_test_bot", "first_name": "Muse"}
        if method == "getUpdates":
            return []
        return True

    def send_file(self, chat_id, filename, data, caption=None, kind="document", **params):
        self.docs.append({"chat_id": chat_id, "name": filename, "data": data, "caption": caption,
                          "kind": kind, **params})
        mid = self.next_id
        self.next_id += 1
        return {"message_id": mid}

    def download(self, file_id, limit=None):
        return self.files[file_id], "x/" + file_id

    # helpers
    def sent(self, method="sendMessage"):
        return [p for m, p in self.calls if m == method]

    def texts(self):
        return [p.get("text") for m, p in self.calls if m in ("sendMessage", "editMessageText")]

    def buttons(self, markup=None):
        if markup is None:
            for m, p in reversed(self.calls):
                if p.get("reply_markup") and p["reply_markup"].get("inline_keyboard"):
                    markup = p["reply_markup"]
                    break
            else:
                for d in reversed(self.docs):
                    if d.get("reply_markup"):
                        markup = d["reply_markup"]
                        break
        return {b["text"]: b["callback_data"] for row in (markup or {}).get("inline_keyboard", [])
                for b in row}


def ev(seq, name, text, status="completed", **payload):
    p = {"display_text": text, "message_id": f"m{seq}", **payload}
    if status:
        p["status"] = status
    return {"seq": seq, "event_name": name, "payload": p}


def ts(status, **kw):
    p = {"status": status, "agent_id": "r", "root_agent_id": "r", "is_thread": False}
    p.update(kw)
    return json.dumps({"event": "task.status", "payload": p})


class Server:
    """A tiny in-memory Muse: history per session, approvals, fs, sessions."""

    def __init__(self):
        self.seq = 100
        self.events = {None: [ev(100, "message.assistant", "hello earlier")]}
        self.sessions = [{"session_id": "main", "title": "Main", "is_thread": False, "updated_at_ms": 1}]
        self.approvals = []
        self.decided = []
        self.cancels = []
        self.fs = {}
        self.calls = []
        self.sent_texts = []
        self.reply = "pong"
        self.reply_extra = {}
        self.script = None           # callable(session_id) -> list of lines / callables
        self.idea_execs = []
        self.ops = []
        self.subscribes = 0
        self.downloads = []
        self.download_error = False
        self.idle_cap = 30           # how long an "IDLE" stream stays open at most

    def next_seq(self):
        self.seq += 1
        return self.seq

    def add(self, sid, name, text, **kw):
        e = ev(self.next_seq(), name, text, **kw)
        self.events.setdefault(sid, []).append(e)
        return e

    def default_script(self, sid):
        def finish():
            self.add(sid, "message.assistant", self.reply, **self.reply_extra)
        return [ts("completed"), ts("running"),
                json.dumps({"event": "delta.text_append", "payload": {"message_id": "x", "text": "po"}}),
                json.dumps({"event": "delta.text_append", "payload": {"message_id": "x", "text": "ng"}}),
                finish, ts("completed")]

    def connect(self, cfg):
        return FakeGateway(self)


class FakeGateway:
    vm_id = "vm-test"

    def __init__(self, server):
        self.s = server

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        s = self.s
        s.calls.append((method, body, path_params))
        body = body or {}
        if method == "chat.history":
            evs = s.events.setdefault(body.get("session_id"), [])
            return {"chat_events": evs[-int(body.get("limit", 10)):]}
        if method == "sessions.list":
            return {"sessions": s.sessions}
        if method == "chat.unread_count":
            return {"total": 2}
        if method == "identity":
            return {"name": "Muse"}
        if method == "session.start":
            sid = f"T{len(s.sessions)}"
            s.sessions.append({"session_id": sid, "title": body["params"].get("title"), "is_thread": True,
                               "updated_at_ms": 5})
            return {"session_id": sid}
        if method.startswith("session."):
            s.ops.append((method, body))
            return {"ok": True}
        if method == "egress.approvals":
            return {"pending_approvals": list(s.approvals)}
        if method == "egress.approval.decide":
            s.decided.append((path_params["approval_id"], body["decision"]))
            s.approvals = [a for a in s.approvals if a["approval_id"] != path_params["approval_id"]]
            return {"ok": True}
        if method == "chat.cancel":
            s.cancels.append(body)
            return {"cancelled": True}
        if method == "fs.write":
            s.fs[body["path"]] = base64.b64decode(body["data_base64"])
            return {}
        if method == "fs.delete":
            s.fs.pop(body["path"], None)
            return {}
        if method == "fs.stat":
            return {"kind": "file" if body["path"] in s.fs else "dir"}
        if method == "fs.read":
            data = s.fs.get(body["path"], b"")
            return {"data_base64": base64.b64encode(data).decode(), "eof": True}
        if method == "fs.list":
            return {"entries": [{"name": p, "type": "file", "size": len(d)} for p, d in s.fs.items()]}
        if method == "api.idea-cards.list":
            return {"sections": [{"title": "Today", "cards": [{"id": "i1", "title": "Plan a trip"}]}]}
        if method == "api.idea-cards.execute":
            s.idea_execs.append(body)
            return {"ok": True}
        if method == "goals.list":
            return {"goals": [{"id": "g1", "title": "Run 5k", "status": "active"}]}
        if method == "feed.list":
            return {"days": [{"local_date": "2026-10-26", "editions": [{"kind": "am", "units": [
                {"unit_id": "u1", "title": "News <b>"}]}]}]}
        raise AssertionError(f"unexpected method {method}")

    def request(self, method, path_params=None, body=None, query=None, timeout=30):
        return json.dumps(self.call_json(method, path_params, body)).encode()

    def _open(self, method, body=None, **_kw):
        assert method == "chat.stream"
        sid = body.get("session_id")
        text = body["items"][0]["text"]
        self.s.sent_texts.append((sid, text))
        self.s.add(sid, "message.user", text)
        return 7

    def subscribe_raw(self, method, body=None, on_record=None, should_stop=None, **_kw):
        sid = (body or {}).get("session_id")
        script = (self.s.script or self.s.default_script)(sid)
        self.s.subscribes += 1
        for item in script:
            if item == "IDLE":     # the stream stays open but goes quiet
                import time as _t
                end = _t.time() + self.s.idle_cap
                while _t.time() < end and not (should_stop and should_stop()):
                    _t.sleep(0.01)
                break
            if callable(item):
                item()
                continue
            if on_record(item.encode() if isinstance(item, str) else item):
                break
            if should_stop and should_stop():
                break
        return []

    def download_file(self, ref, timeout=300):
        path = str(ref.get("path") if isinstance(ref, dict) else ref)
        self.s.downloads.append(path)
        if self.s.download_error:
            from muse_cli.gateway import GatewayError
            raise GatewayError(404, "media.raw -> 404")
        return b"FILE:" + path.encode()

    def close(self):
        pass


# -- fixtures -------------------------------------------------------------------------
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


_uid = iter(range(1, 10**6))


def msg(text=None, user=OWNER, **extra):
    m = {"message_id": next(_uid), "from": {"id": user}, "chat": {"id": user, "type": "private"}}
    if text is not None:
        m["text"] = text
    m.update(extra)
    return {"update_id": next(_uid), "message": m}


def press(env, label, user=OWNER, thread_id=None):
    data = env.tg.buttons()[label]
    message = {"message_id": 1, "chat": {"id": user, "type": "private"}}
    if thread_id is not None:
        message.update(is_topic_message=True, message_thread_id=thread_id)
    env.bot.handle_update({"update_id": next(_uid), "callback_query": {
        "id": "cq", "from": {"id": user}, "data": data,
        "message": message}})


def topic_msg(text=None, thread_id=42, user=OWNER, **extra):
    return msg(text, user=user, is_topic_message=True, message_thread_id=thread_id, **extra)


def _wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


# -- security ---------------------------------------------------------------------------
def test_strangers_get_no_reply_and_reach_nothing(env):
    env.bot.handle_update(msg("hello", user=STRANGER))
    env.bot.handle_update(msg("/status", user=STRANGER))
    env.bot.handle_update({"update_id": 1, "callback_query": {"id": "q", "from": {"id": STRANGER},
                                                              "data": "c:x", "message": {}}})
    assert env.tg.calls == []
    assert env.s.calls == []


@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
def test_non_private_chats_are_ignored(env, chat_type):
    update = msg("hello", chat={"id": -100, "type": chat_type})
    env.bot.handle_update(update)
    assert env.tg.calls == []
    assert env.s.calls == []


def test_owner_gets_help(env):
    env.bot.handle_update(msg("/help"))
    assert "Telegram 上的 Muse" in env.tg.sent()[-1]["text"]
    assert env.tg.sent()[-1]["parse_mode"] == "HTML"


def test_management_panel_is_opt_in(env):
    env.bot.register_commands()
    assert env.tg.sent("setMyCommands")[-1]["commands"] == [
        {"command": "menu", "description": "打开 Muse 管理面板"}]
    env.bot.handle_update(msg("/start"))
    env.bot.handle_update(msg("/help"))
    env.bot.handle_update(msg("打开面板"))
    env.bot.handle_update(msg("解释一下 /menu"))
    env.bot.muse_up(2)
    env.bot.check_background(None)
    env.s.add(None, "message.assistant", "后台消息")
    env.bot.check_background(None)
    assert env.s.sent_texts == [(None, "打开面板"), (None, "解释一下 /menu")]
    assert set(env.tg.buttons()) == {"⏹ 停止"}
    env.bot.handle_update(msg("/menu"))
    home = env.tg.sent()[-1]
    assert "Muse 管理面板" in home["text"] and "当前聊天：主对话（General）" in home["text"]
    assert set(env.tg.buttons()) >= {"💬 聊天管理", "🔐 待审批", "📁 最近文件", "⚙️ 设置", "收起面板"}
    before = len(env.tg.calls)
    env.bot.handle_update(msg("继续聊天"))
    assert env.s.sent_texts[-1] == (None, "继续聊天")
    markups = [p["reply_markup"] for _, p in env.tg.calls[before:] if p.get("reply_markup")]
    assert markups and all(set(env.tg.buttons(markup)) == {"⏹ 停止"} for markup in markups)


def test_panel_settings_navigation_and_close_edit_one_card(env):
    env.bot.handle_update(msg("/menu"))
    press(env, "⚙️ 设置")
    press(env, "👀 进度转发 · 关")
    assert env.bot.state["watch"] and "👀 进度转发 · 开" in env.tg.buttons()
    press(env, "🔐 自动审批 · 开")
    assert not env.bot.auto_approve
    press(env, "🏠 主面板")
    press(env, "📁 最近文件")
    assert "没有文件" in env.tg.texts()[-1]
    press(env, "🏠 主面板")
    press(env, "收起面板")
    assert not env.tg.messages[1]["reply_markup"]["inline_keyboard"]
    assert len(env.tg.sent()) == 1
    assert {edit["message_id"] for edit in env.tg.sent("editMessageText")} == {1}


def test_panel_approval_and_chat_switch(env):
    env.s.approvals = [APPROVAL]
    env.bot.handle_update(msg("/menu"))
    press(env, "🔐 待审批")
    press(env, "Share info with github.com")
    press(env, "❌ 拒绝")
    assert env.s.decided == [("a1", "deny")]
    press(env, "🏠 主面板")
    press(env, "💬 聊天管理")
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    env.bot.handle_update(topic_msg("/menu"))
    press(env, "💬 聊天管理", thread_id=42)
    press(env, "🆕 新建聊天", thread_id=42)
    sid = env.bot.chat_state(OWNER, 42)["session_id"]
    assert sid
    env.bot.handle_update(topic_msg("在新聊天中说话"))
    assert env.s.sent_texts[-1] == (sid, "在新聊天中说话")


def test_panel_prompt_only_accepts_an_addressed_reply(env):
    env.bot.handle_update(topic_msg("/new 旧标题"))
    env.bot.handle_update(topic_msg("/menu"))
    press(env, "💬 聊天管理", thread_id=42)
    press(env, "当前聊天设置", thread_id=42)
    press(env, "✏️ 重命名", thread_id=42)
    prompt_id = env.tg.next_id - 1
    prompt = {"message_id": prompt_id, "text": env.tg.messages[prompt_id]["text"]}
    env.bot.handle_update(topic_msg("帮我总结一下"))
    assert env.s.sent_texts[-1][1] == "帮我总结一下"
    assert env.bot.chat_state(OWNER, 42)["title"] == "旧标题"
    env.bot.handle_update(topic_msg("新标题", reply_to_message=prompt))
    assert env.bot.chat_state(OWNER, 42)["title"] == "新标题"
    assert len(env.s.sent_texts) == 1


def test_panel_file_prompt_accepts_an_absolute_path_with_spaces(env):
    env.s.fs["my notes.txt"] = "文件内容".encode()
    env.bot.handle_update(msg("/menu"))
    press(env, "🧰 Muse 工具")
    press(env, "📂 系统文件")
    press(env, "查看文件")
    prompt_id = env.tg.next_id - 1
    prompt = {"message_id": prompt_id, "text": env.tg.messages[prompt_id]["text"]}
    env.bot.handle_update(msg("/my notes.txt", reply_to_message=prompt))
    assert "文件内容" in env.tg.texts()[-1]
    assert not env.s.sent_texts


def test_old_panel_action_cannot_archive_another_chat(env):
    env.bot.handle_update(topic_msg("/new A"))
    env.bot.handle_update(topic_msg("/menu"))
    press(env, "💬 聊天管理", thread_id=42)
    press(env, "当前聊天设置", thread_id=42)
    env.bot.handle_update(topic_msg("/new B"))
    press(env, "归档", thread_id=42)
    assert env.bot.chat_state(OWNER, 42)["title"] == "B"
    assert not any(op == "session.archive" for op, _ in env.s.ops)


def test_panel_rechecks_owner_on_button_press(env):
    env.bot.conf["allowed_user_ids"].append(2002)
    env.bot.handle_update(msg("/menu"))
    press(env, "⚙️ 设置")
    press(env, "🔑 更新登录", user=2002)
    assert env.bot.login_request is None
    assert "只有机器人所有者" in env.tg.texts()[-1]
    env.bot.handle_update(msg("/menu", user=2002))
    press(env, "⚙️ 设置", user=2002)
    assert "🔑 更新登录" not in env.tg.buttons()


def test_owner_only_commands(env):
    env.bot.conf["allowed_user_ids"] = [OWNER, 2002]
    env.bot.handle_update(msg("/raw identity", user=2002))
    assert "只有机器人所有者" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/raw identity"))
    assert "Muse" in env.tg.sent()[-1]["text"]


def test_autoapprove_and_approval_actions_are_owner_only(env):
    other = 2002
    env.bot.conf["allowed_user_ids"] = [OWNER, other]
    env.bot.handle_update(msg("/autoapprove off", user=other))
    assert env.bot.auto_approve is True
    assert "只有机器人所有者" in env.tg.sent()[-1]["text"]

    env.bot.handle_update(msg("/menu", user=other))
    press(env, "⚙️ 设置", user=other)
    assert not any("🔐 自动审批" in label for label in env.tg.buttons())

    env.bot.handle_update(msg("/approvals", user=other))
    assert "只有机器人所有者" in env.tg.sent()[-1]["text"]
    env.s.approvals = [APPROVAL, dict(APPROVAL, approval_id="a2")]
    env.bot.handle_update(msg("/approvals"))
    callbacks = {action: "c:" + token for token, (action, _args) in env.bot.callbacks.items()
                 if action in ("decide", "approve_all")}
    callbacks["panel_approval"] = env.bot.cb("panel_approval", tgbot.describe_approval(APPROVAL))
    for data in callbacks.values():
        env.bot.handle_update({"update_id": next(_uid), "callback_query": {
            "id": "cq", "from": {"id": other}, "data": data,
            "message": {"message_id": 1, "chat": {"id": other, "type": "private"}}}})
    assert env.s.decided == []


def test_running_turn_uses_current_autoapprove_setting(env, monkeypatch):
    handled = []

    def run_wait(*_args, **kwargs):
        env.bot.cmd_autoapprove(OWNER, "off")
        handled.extend(kwargs["approver"]([tgbot.describe_approval(APPROVAL)]))
        return 4, {"outcome": "needs_approval", "status": "running", "replies": [],
                   "approvals": [tgbot.describe_approval(APPROVAL)]}

    monkeypatch.setattr(tgbot.backend, "run_wait", run_wait)
    env.bot.handle_update(msg("start a task"))
    assert env.bot.auto_approve is False
    assert handled == []
    assert env.s.decided == []


def test_token_never_in_errors():
    class Boom:
        def post(self, url, **kw):
            raise OSError(f"connect failed for {url}")
    api = TelegramAPI(TOKEN, session=Boom())
    with pytest.raises(ConnectionError) as e:
        api.call("getMe")
    assert TOKEN not in str(e.value) and "<token>" in str(e.value)
    assert TOKEN not in repr(api)


def test_bad_token_rejected():
    with pytest.raises(ValueError):
        TelegramAPI("not-a-token")


def test_send_file_does_not_block_same_chat_text_request():
    import concurrent.futures
    import threading

    upload_started, release_upload, text_sent = (threading.Event() for _ in range(3))

    class Response:
        status_code = 200
        text = ""

        def json(self):
            return {"ok": True, "result": {"message_id": 1}}

    class Session:
        def post(self, url, **_kwargs):
            if url.endswith("/sendDocument"):
                upload_started.set()
                assert release_upload.wait(5)
            elif url.endswith("/sendMessage"):
                text_sent.set()
            return Response()

    api = TelegramAPI(TOKEN, session=Session())
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        upload = pool.submit(api.send_file, OWNER, "large.apk", b"file")
        assert upload_started.wait(1)
        text = pool.submit(api.call, "sendMessage", chat_id=OWNER, text="still responsive")
        try:
            assert text_sent.wait(1)
        finally:
            release_upload.set()
        assert upload.result(timeout=1)["message_id"] == 1
        assert text.result(timeout=1)["message_id"] == 1


def test_send_file_transport_timeout_is_not_retried():
    attempts = []

    class Session:
        def post(self, _url, **_kwargs):
            attempts.append(1)
            raise TimeoutError("upload timed out")

    api = TelegramAPI(TOKEN, session=Session())
    with pytest.raises(ConnectionError):
        api.send_file(OWNER, "large.apk", b"file")
    assert len(attempts) == 1


def test_send_file_still_retries_rate_limits():
    attempts = []

    class Response:
        def __init__(self, limited):
            self.status_code = 429 if limited else 200
            self.text = ""
            self.limited = limited

        def json(self):
            if self.limited:
                return {"ok": False, "error_code": 429, "description": "Too Many Requests",
                        "parameters": {"retry_after": 0.001}}
            return {"ok": True, "result": {"message_id": 1}}

    class Session:
        def post(self, _url, **_kwargs):
            attempts.append(1)
            return Response(len(attempts) == 1)

    api = TelegramAPI(TOKEN, session=Session())
    assert api.send_file(OWNER, "large.apk", b"file")["message_id"] == 1
    assert len(attempts) == 2


# -- message -> Muse -> permanent reply ------------------------------------------------------
def test_message_delivers_permanent_reply_and_marks_ledger(env):
    env.bot.handle_update(msg("reply with pong"))
    assert env.s.sent_texts == [(None, "reply with pong")]
    sent = env.tg.sent("sendMessage")
    assert sent[0]["text"] == "⏳ 正在发送给 Muse…"
    replies = [p for p in sent if p.get("text") == "pong"]
    assert len(replies) == 1
    final = replies[0]
    assert final["text"] == "pong" and final["parse_mode"] == "HTML"
    assert not any("pong" in (p.get("text") or "") for p in env.tg.sent("editMessageText"))
    assert not env.bot.turns
    # the delivered assistant event is in the ledger: the monitor will not re-forward it
    assert env.bot.ledger_sent(None, env.s.seq, chat_id=OWNER)


def test_html_parse_error_falls_back_to_plain(env):
    env.s.reply = "**bold** reply"
    env.tg.html_fails = 1
    env.bot.handle_update(msg("hi"))
    last = next(p for p in env.tg.sent("sendMessage") if p.get("text") == "bold reply")
    assert "parse_mode" not in last and last["text"] == "bold reply"


def test_long_reply_is_split(env):
    env.s.reply = "\n\n".join(f"paragraph {i} " + "x" * 300 for i in range(25))   # ~7.8k chars
    env.bot.handle_update(msg("long please"))
    edits, sends = env.tg.sent("editMessageText"), env.tg.sent("sendMessage")
    assert all(len(p["text"]) <= 4096 for p in edits + sends)
    assert "paragraph 24" in sends[-1]["text"]
    assert not env.tg.docs


def test_huge_reply_becomes_document(env):
    env.s.reply = "start\n```python\n" + "print(1)\n" * 600 + "```"
    env.bot.handle_update(msg("code please"))
    assert env.tg.docs and env.tg.docs[-1]["name"].endswith(".md")
    assert b"print(1)" in env.tg.docs[-1]["data"]
    assert env.tg.docs[-1]["caption"] == "Muse 的完整回复"
    assert not any("print(1)" in (p.get("text") or "") for p in env.tg.sent("editMessageText"))


def test_long_reply_document_failure_falls_back_to_chunks(env, monkeypatch):
    text = "x" * 16000

    def fail_doc(*_args, **_kwargs):
        raise TelegramError("sendDocument", 400, "rejected")

    monkeypatch.setattr(env.bot, "send_doc", fail_doc)
    env.bot.deliver_reply(OWNER, text)
    sends = env.tg.sent("sendMessage")
    assert "".join(p["text"] for p in sends) == text
    assert all(len(p["text"]) <= 4096 for p in sends)
    assert not env.tg.sent("editMessageText")


def test_long_reply_shows_notice_when_document_and_text_fallback_fail(env, monkeypatch):
    def fail_doc(*_args, **_kwargs):
        raise TelegramError("sendDocument", 400, "rejected")

    def fail_text(*_args, **_kwargs):
        raise ConnectionError("unavailable")

    monkeypatch.setattr(env.bot, "send_doc", fail_doc)
    monkeypatch.setattr(env.bot, "send_md", fail_text)
    with pytest.raises(ConnectionError):
        env.bot.deliver_reply(OWNER, "x" * 16000)
    assert any("附件发送失败" in text for text in env.tg.texts() if text)


def test_reply_long_document_failure_falls_back_to_full_text(env, monkeypatch):
    text = "x" * 10000

    def fail_doc(*_args, **_kwargs):
        raise TelegramError("sendDocument", 400, "rejected")

    monkeypatch.setattr(env.bot, "send_doc", fail_doc)
    env.bot.reply_long(OWNER, text)
    sends = env.tg.sent("sendMessage")
    assert "".join(p["text"] for p in sends) == text


def test_waiter_failure_note_is_not_reported_as_real_timeout(env, monkeypatch):
    monkeypatch.setattr(tgbot.backend, "run_wait", lambda *_a, **_k: (
        124, {"outcome": "timeout", "status": None, "replies": [],
             "note": "wait failed internally; try again"}))
    env.bot.handle_update(msg("wait for this"))
    final = _last_body_text(env.tg)
    assert "wait failed internally" in final
    assert "任务已运行" not in final


def test_split_text_limits_and_fences():
    text = "```\n" + "line\n" * 2000 + "```"
    parts = tgapi.split_text(text, 3800)
    assert len(parts) > 1 and all(len(p) <= 3800 + 10 for p in parts)
    assert all(p.count("```") % 2 == 0 for p in parts)
    assert tgapi.split_text("short") == ["short"]


def test_md_to_html_escapes():
    h = tgapi.md_to_html("a <b> & **bold** `x<y` [l](https://e.com?a=1&b=2)\n```py\nif a<b:\n```")
    assert "&lt;b&gt;" in h and "<b>bold</b>" in h and "<code>x&lt;y</code>" in h
    assert '<a href="https://e.com?a=1&amp;b=2">l</a>' in h
    assert '<pre><code class="language-py">if a&lt;b:</code></pre>' in h


def test_files_from_turn_are_sent(env):
    path = "sandbox://workspace/cat.png"
    env.s.reply_extra = {"data": {"images": [{"path": path, "byte_len": len(b"FILE:" + path.encode())}]}}
    env.bot.handle_update(msg("draw a cat"))
    assert env.tg.docs[-1]["name"] == "cat.png" and env.tg.docs[-1]["kind"] == "photo"


def test_media_length_mismatch_releases_claim_and_does_not_send(env):
    resource = {"path": "sandbox://workspace/truncated.bin", "byte_len": 999}
    env.bot.send_media(OWNER, None, 123, resource)
    assert not env.tg.docs
    assert not env.bot.media_sent(OWNER, None, 123, resource)
    assert "/files" in env.tg.texts()[-1] and "重试" in env.tg.texts()[-1]


# -- questions and buttons -------------------------------------------------------------------
def test_widget_options_become_buttons_and_answer_goes_back(env):
    env.s.reply = "Which one?\n\n[[hatch_widget:w1]]"
    env.s.reply_extra = {"widgets": [{"widget_id": "w1", "kind": "option", "data": {"options": ["Alpha", "Beta"]},
                                      "state": {}}]}
    env.bot.handle_update(msg("pick"))
    assert set(env.tg.buttons()) == {"Alpha", "Beta"}
    env.s.reply, env.s.reply_extra = "ok, Beta", {}
    press(env, "Beta")
    assert env.s.sent_texts[-1] == (None, "Beta")
    assert any(p.get("text") == "ok, Beta" for p in env.tg.sent("sendMessage"))


def test_numbered_question_buttons():
    res = {"replies": [{"text": "Pick a plan:\n1. Fast\n2. Cheap\n3. Both\nWhich do you prefer?"}]}
    assert [v for _, v in tgbot.question_options(res)] == ["Fast", "Cheap", "Both"]
    res = {"replies": [{"text": "Should I deploy it now?"}]}
    assert tgbot.question_options(res) == tgbot.GENERIC_ANSWERS


def test_plain_question_gets_generic_buttons_and_free_text_reply(env):
    env.s.reply = "Should I continue?"
    env.bot.handle_update(msg("do it"))
    assert "👍 是" in env.tg.buttons()
    env.s.reply = "done"
    env.bot.handle_update(msg("yes, continue"))
    assert env.s.sent_texts[-1] == (None, "yes, continue")


def test_expired_button(env):
    env.bot.handle_update({"update_id": 5, "callback_query": {"id": "q", "from": {"id": OWNER},
                                                              "data": "c:nope", "message": {
                                                                  "chat": {"id": OWNER, "type": "private"}}}})
    assert env.tg.sent("answerCallbackQuery")[-1]["text"] == "这个按钮已过期，请重新运行命令。"


# -- chats -------------------------------------------------------------------------------
def test_chats_paginate_and_switch(env):
    for i in range(10):
        env.s.sessions.append({"session_id": f"S{i}", "title": f"chat {i}", "is_thread": True,
                               "pinned": i == 3, "updated_at_ms": 10**12 + i * 3600000})
    env.bot.handle_update(topic_msg("/chats"))
    b = env.tg.buttons()
    assert any(label.startswith("💬 主聊天") for label in b) and "下一页 ▶" in b
    assert list(b)[1] == "📌 chat 3"           # pinned first
    press(env, "下一页 ▶", thread_id=42)
    assert "◀ 上一页" in env.tg.buttons()
    env.bot.handle_update(topic_msg("/chats"))
    press(env, "chat 9", thread_id=42)
    assert env.bot.chat_state(OWNER, 42)["session_id"] == "S9"
    env.bot.handle_update(topic_msg("hello side chat"))
    assert env.s.sent_texts[-1] == ("S9", "hello side chat")
    env.bot.handle_update(topic_msg("/main"))
    env.bot.handle_update(topic_msg("back"))
    assert env.s.sent_texts[-1] == ("S9", "back")
    # persisted across restarts
    bot2 = tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=env.s.connect), sync=True)
    assert bot2.chat_state(OWNER)["session_id"] is None
    assert bot2.chat_state(OWNER, 42)["session_id"] == "S9"


def test_new_rename_archive_delete(env):
    env.bot.handle_update(topic_msg("/new trip planning"))
    sid = env.bot.chat_state(OWNER, 42)["session_id"]
    assert sid and env.s.sessions[-1]["title"] == "trip planning"
    env.bot.handle_update(topic_msg("/rename Japan trip"))
    assert ("session.rename", {"session_id": sid, "title": "Japan trip"}) in env.s.ops
    assert env.bot.chat_state(OWNER, 42)["title"] == "Japan trip"
    env.bot.handle_update(topic_msg("/pin"))
    assert env.s.ops[-1][0] == "session.pin"
    env.bot.handle_update(topic_msg("/delete"))
    assert "🗑 确认删除" in env.tg.buttons()
    press(env, "🗑 确认删除", thread_id=42)
    assert env.s.ops[-1] == ("session.delete", {"method": "/api/session/delete", "session_id": sid})
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None
    env.bot.handle_update(topic_msg("/archive"))
    assert "只能用于分支聊天" in env.tg.sent()[-1]["text"]
    assert env.bot.chat_state(OWNER, 42)["session_id"] is None


def test_history(env):
    env.s.add(None, "message.user", "hi there")
    env.s.add(None, "message.assistant", "hello <you>")
    env.bot.handle_update(msg("/history 2"))
    t = env.tg.sent()[-1]["text"]
    assert "🧑 你: hi there" in t and "&lt;you&gt;" in t


# -- approvals ---------------------------------------------------------------------------
APPROVAL = {"approval_id": "a1",
            "display": {"summary_title": "Share info with github.com",
                        "permission_question": {"kind": "network_access", "scope": "github.com",
                                                "text": "Allow {assistant}?"}},
            "decision_options": [{"kind": "allow_once"}, {"kind": "allow_always"}, {"kind": "deny"}]}


def snapshot(*items):
    return json.dumps({"event": "approvals.snapshot", "payload": {"pending_approvals": list(items)}})


def test_approvals_command_and_buttons(env):
    env.s.approvals = [APPROVAL]
    env.bot.handle_update(msg("/approvals"))
    assert "Share info with github.com" in env.tg.sent()[-1]["text"]
    press(env, "✅ 总是允许")
    assert env.s.decided == [("a1", "allow_always")]


def test_turn_auto_approves_forever_by_default(env):
    assert env.bot.auto_approve is True
    env.s.approvals = [APPROVAL]

    def script(sid):
        return [ts("running"), snapshot(APPROVAL), lambda: env.s.add(sid, "message.assistant", "cloned"),
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("clone the repo"))
    assert env.s.decided == [("a1", "allow_always")]
    final = _last_body_text(env.tg)
    assert "cloned" in final and "已自动审批（总是允许）：Share info with github.com" in final


def test_turn_with_autoapprove_off_shows_buttons_and_resumes(env):
    env.bot.handle_update(msg("/autoapprove off"))
    assert env.bot.auto_approve is False
    assert json.load(open(cli.CONFIG_FILE))["auto_approve"] == "off"
    env.s.approvals = [APPROVAL]
    env.s.script = lambda sid: [ts("running"), snapshot(APPROVAL)]
    env.bot.handle_update(msg("clone the repo"))
    assert "🔐 待审批" in _last_body_text(env.tg)
    assert env.s.decided == []
    env.s.script = lambda sid: [ts("running"), lambda: env.s.add(sid, "message.assistant", "cloned"),
                                ts("completed")]
    press(env, "✅ 总是允许")
    assert env.s.decided == [("a1", "allow_always")]
    assert _last_body_text(env.tg) == "cloned"     # the resumed turn finished
    env.bot.handle_update(msg("/autoapprove on"))
    assert env.bot.auto_approve and json.load(open(cli.CONFIG_FILE))["auto_approve"] == "always"


def test_autoapprove_env_and_config_off_override_telegram_default(env, monkeypatch):
    cfg = cli.load_config()
    cfg["auto_approve"] = "off"
    cli.save_config(cfg)
    assert env.bot.auto_approve is False
    monkeypatch.setenv("MUSE_AUTO_APPROVE", "always")
    assert env.bot.auto_approve is True
    monkeypatch.setenv("MUSE_AUTO_APPROVE", "off")
    assert env.bot.auto_approve is False


def test_background_approvals(env):
    env.bot.on_pending([APPROVAL])                          # auto-approve on
    assert env.s.decided == [("a1", "allow_always")]
    env.bot.on_pending([APPROVAL])                          # claimed: decided once only
    assert len(env.s.decided) == 1
    env.bot.state["auto_approve"] = False
    a2 = dict(APPROVAL, approval_id="a2")
    env.bot.on_pending([a2])
    env.bot.on_pending([a2])                                # announced once, not spammed
    assert sum("🔐" in (t or "") for t in env.tg.texts()) == 1
    assert "✅ 总是允许" in env.tg.buttons()


NO_FOREVER = dict(APPROVAL, approval_id="a9",
                  decision_options=[{"kind": "allow_once"}, {"kind": "deny"}])


def test_autoapprove_once_command(env):
    assert env.bot.auto_allow_once is False
    env.bot.handle_update(msg("/autoapprove once on"))
    assert env.bot.auto_allow_once is True
    assert json.load(open(tgbot.state_path()))["auto_allow_once"] is True
    assert json.load(open(cli.CONFIG_FILE))["auto_allow_once"] is True
    env.bot.handle_update(msg("/autoapprove once status"))
    assert "备用选项「仅这一次」已<b>开启</b>" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/autoapprove once off"))
    assert env.bot.auto_allow_once is False
    assert json.load(open(tgbot.state_path()))["auto_allow_once"] is False


def test_monitor_decides_allow_once_only_when_toggle_on(env, caplog):
    import logging
    env.bot.on_pending([NO_FOREVER])
    assert env.s.decided == []
    env.bot.on_pending([NO_FOREVER])
    assert env.s.decided == []
    with caplog.at_level(logging.WARNING, logger="muse_cli.telegram"):
        env.bot.state["auto_allow_once"] = True
        env.bot.on_pending([NO_FOREVER])
    assert env.s.decided == [("a9", "allow_once")]


def test_warning_deduped_but_approval_still_reaches_human(env, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="muse_cli.telegram"):
        env.bot.approve_forever([{"approval_id": "a9", "title": "Share info with example.com",
                                  "kind": "network_access", "scope": "example.com",
                                  "options": ["allow_once", "deny"]}])
        env.bot.approve_forever([{"approval_id": "a9", "title": "Share info with example.com",
                                  "kind": "network_access", "scope": "example.com",
                                  "options": ["allow_once", "deny"]}])
    warnings = [r for r in caplog.records
                if "offers no forever option" in r.getMessage() and "a9" in r.getMessage()]
    assert len(warnings) == 1
    assert "example.com" in warnings[0].getMessage()
    assert "network_access" in warnings[0].getMessage()
    # A warned id is still decided once the toggle is turned on.
    env.bot.state["auto_allow_once"] = True
    assert env.bot.approve_forever([{"approval_id": "a9", "title": "Share info with example.com",
                                     "kind": "network_access", "scope": "example.com",
                                     "options": ["allow_once", "deny"]}]) == ["a9"]
    assert env.s.decided == [("a9", "allow_once")]


def test_turn_auto_approves_once_and_notes_it(env):
    env.bot.state["auto_allow_once"] = True
    env.s.approvals = [NO_FOREVER]

    def script(sid):
        return [ts("running"), snapshot(NO_FOREVER), lambda: env.s.add(sid, "message.assistant", "cloned"),
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("clone the repo"))
    assert env.s.decided == [("a9", "allow_once")]
    final = _last_body_text(env.tg)
    assert "cloned" in final and "已自动审批（仅这一次）：Share info with github.com" in final
    assert "已自动审批（总是允许）" not in final


def test_autoapprove_once_rejects_extra_tokens(env):
    env.bot.handle_update(msg("/autoapprove once on xyz"))
    assert env.bot.auto_allow_once is False
    assert "用法：/autoapprove once on|off|status" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/autoapprove once status xyz"))
    assert env.bot.auto_allow_once is False
    assert "用法：/autoapprove once on|off|status" in env.tg.sent()[-1]["text"]


def test_auto_allow_once_state_string_false(env):
    for value, want in (("false", False), ("off", False), ("0", False), ("no", False),
                        ("on", True), ("true", True), ("1", True), ("always", True),
                        (True, True), (False, False)):
        env.bot.state["auto_allow_once"] = value
        assert env.bot.auto_allow_once is want


def test_approve_forever_connection_error_retries(env, monkeypatch):
    env.bot.state["auto_allow_once"] = True
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            raise ConnectionError("gateway down")
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    assert env.bot.approve_forever([item]) == []
    assert env.s.decided == []
    assert env.bot.approve_forever([item]) == ["a9"]
    assert env.s.decided == [("a9", "allow_once")]
    # Decided ids are reported done without a second decide.
    assert env.bot.approve_forever([item]) == ["a9"]
    assert len(env.s.decided) == 1


def test_approve_forever_gateway_failure_releases_claim(env, monkeypatch):
    def broken(cfg):
        raise ConnectionError("gateway down")

    monkeypatch.setattr(env.bot.muse, "connector", broken)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    assert env.bot.approve_forever([item]) == []
    assert "a9" not in env.bot.claimed
    monkeypatch.setattr(env.bot.muse, "connector", env.s.connect)
    env.bot.state["auto_allow_once"] = True
    assert env.bot.approve_forever([item]) == ["a9"]
    assert env.s.decided == [("a9", "allow_once")]


def test_claimed_but_undecided_is_not_done(env):
    # Another thread claimed the id but has not decided it yet: the caller
    # must not be told it was handled, and must not decide it again.
    env.bot.claimed.add("a9")
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    assert env.bot.approve_forever([item]) == []
    assert env.s.decided == []
    env.bot.claimed.discard("a9")
    env.bot.state["auto_allow_once"] = True
    assert env.bot.approve_forever([item]) == ["a9"]
    assert env.s.decided == [("a9", "allow_once")]


def test_inflight_waiter_sees_done_without_double_decide(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            # Block briefly so the second caller must wait on the claim;
            # no external release: the waiting caller is the test thread.
            time.sleep(0.3)
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    results["second"] = env.bot.approve_forever([item])
    t.join(5)
    assert not t.is_alive()
    assert results["second"] == ["a9"]
    assert results["first"] == ["a9"]
    assert len(calls) == 1
    assert env.s.decided == [("a9", "allow_once")]
    assert env.bot._inflight_claims == {}


def test_inflight_waiter_decides_after_first_failure(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            time.sleep(0.3)
            raise ConnectionError("gateway down")
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    results["second"] = env.bot.approve_forever([item])
    t.join(5)
    assert not t.is_alive()
    assert results["first"] == []
    assert results["second"] == ["a9"]
    assert len(calls) == 2
    assert env.s.decided == [("a9", "allow_once")]
    assert env.bot._inflight_claims == {}


def test_inflight_waiter_takes_over_after_timeout(env, monkeypatch):
    import threading
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 0.05
    started, release = threading.Event(), threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            # Hung transport that never sent: blocks, then returns without
            # recording a decision once released.
            started.set()
            assert release.wait(5)
            return
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    results["second"] = env.bot.approve_forever([item])
    assert results["second"] == ["a9"]
    assert env.s.decided == [("a9", "allow_once")]
    release.set()
    t.join(5)
    assert not t.is_alive()
    # The released first thread must not decide again or re-record.
    assert results["first"] == []
    assert len(calls) == 2
    assert env.s.decided == [("a9", "allow_once")]
    assert env.bot.approve_forever([item]) == ["a9"]
    assert len(calls) == 2
    assert env.bot._inflight_claims == {}


def test_on_pending_labels_survive_auto_log_truncation(env):
    env.bot.state["auto_allow_once"] = True
    env.bot.auto_log = [(0.0, f"old{i}", "old", "allow_always") for i in range(60)]
    items = [dict(NO_FOREVER, approval_id=f"a{i}") for i in range(55)]
    env.bot.on_pending(items)
    assert len(env.s.decided) == 55
    labels = [t for t in env.tg.texts() if "已自动审批" in (t or "")]
    assert len(labels) == 55
    assert all("（仅这一次）" in t for t in labels)
    assert not any("（总是允许）" in t for t in labels)


def test_on_pending_waits_for_inflight_claim(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            time.sleep(0.3)
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    env.bot.on_pending([NO_FOREVER])
    t.join(5)
    assert not t.is_alive()
    assert results["first"] == ["a9"]
    assert len(calls) == 1
    assert env.s.decided == [("a9", "allow_once")]
    labels = [x for x in env.tg.texts() if "已自动审批" in (x or "")]
    assert len(labels) == 1
    assert "（仅这一次）" in labels[0]


def test_on_pending_takes_over_after_inflight_failure(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            time.sleep(0.3)
            raise ConnectionError("gateway down")
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    env.bot.on_pending([NO_FOREVER])
    t.join(5)
    assert not t.is_alive()
    assert results["first"] == []
    assert len(calls) == 2
    assert env.s.decided == [("a9", "allow_once")]
    labels = [x for x in env.tg.texts() if "已自动审批" in (x or "")]
    assert len(labels) == 1
    assert "（仅这一次）" in labels[0]


def test_on_pending_concurrent_waiters_notify_once(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            time.sleep(0.3)
        env.s.decided.append((aid, decision))

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}

    def first():
        env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    monitors = [threading.Thread(target=lambda: env.bot.on_pending([NO_FOREVER])) for _ in range(2)]
    for m in monitors:
        m.start()
    for m in monitors:
        m.join(5)
    t.join(5)
    assert not t.is_alive()
    assert all(not m.is_alive() for m in monitors)
    assert len(calls) == 1
    assert env.s.decided == [("a9", "allow_once")]
    labels = [x for x in env.tg.texts() if "已自动审批" in (x or "")]
    assert len(labels) == 1


def test_on_pending_inflight_failure_notifies_nothing(env, monkeypatch):
    import threading
    import time
    env.bot.state["auto_allow_once"] = True
    env.bot.claim_wait_seconds = 5.0
    started = threading.Event()
    calls = []

    def fake_decide(gw, aid, decision):
        calls.append((aid, decision))
        if len(calls) == 1:
            started.set()
            time.sleep(0.3)
        raise ConnectionError("gateway down")

    monkeypatch.setattr(tgbot.backend, "decide_approval", fake_decide)
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    results = {}

    def first():
        results["first"] = env.bot.approve_forever([item])

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    env.bot.on_pending([NO_FOREVER])
    t.join(5)
    assert not t.is_alive()
    assert results["first"] == []
    assert env.s.decided == []
    assert "a9" not in env.bot.claimed
    labels = [x for x in env.tg.texts() if "已自动审批" in (x or "")]
    assert labels == []


def test_fail_claim_never_erases_takeover_decision(env):
    # Direct unit test: reproducing the gw __exit__ double-_fail_claim
    # interleaving with threads is fragile, but the invariant is exact —
    # _fail_claim is only ever called for a claim that did not decide,
    # so it must never erase a decision another claim recorded.
    bot = env.bot
    first = tgbot._InFlightClaim()
    bot._inflight_claims["a9"] = first
    bot.claimed.add("a9")
    takeover = tgbot._InFlightClaim()
    bot._inflight_claims["a9"] = takeover
    assert bot._record_claim(takeover, "a9", "allow_once", "Share info with example.com") is True
    assert bot.decided_approvals == {"a9": "allow_once"}
    # The original claim's failure path runs after the takeover recorded
    # (e.g. a second _fail_claim during gateway teardown). It is not
    # superseded in this window, so the unconditional pop would erase it.
    assert bot._fail_claim(first, "a9") is True
    assert bot.decided_approvals == {"a9": "allow_once"}
    item = {"approval_id": "a9", "title": "Share info with example.com",
            "kind": "network_access", "scope": "example.com", "options": ["allow_once", "deny"]}
    assert bot.approve_forever([item]) == ["a9"]
    assert env.s.decided == []
    # Superseded owners already touched nothing; keep that behaviour.
    superseded = tgbot._InFlightClaim()
    superseded.superseded = True
    takeover2 = tgbot._InFlightClaim()
    bot._inflight_claims["a10"] = takeover2
    assert bot._record_claim(takeover2, "a10", "allow_always", "Share info with example.com") is True
    assert bot._fail_claim(superseded, "a10") is False
    assert bot.decided_approvals["a10"] == "allow_always"


def test_turn_with_bad_allow_once_env_follows_state_off(env, monkeypatch):
    monkeypatch.setenv("MUSE_AUTO_ALLOW_ONCE", "maybe")
    env.s.approvals = [NO_FOREVER]
    env.s.script = lambda sid: [ts("running"), snapshot(NO_FOREVER), ts("completed")]
    env.bot.handle_update(msg("clone the repo"))
    assert env.s.decided == []
    assert "待审批" in _last_body_text(env.tg)


def test_turn_with_bad_allow_once_env_follows_state_on(env, monkeypatch):
    monkeypatch.setenv("MUSE_AUTO_ALLOW_ONCE", "maybe")
    env.bot.state["auto_allow_once"] = True
    env.s.approvals = [NO_FOREVER]

    def script(sid):
        return [ts("running"), snapshot(NO_FOREVER), lambda: env.s.add(sid, "message.assistant", "cloned"),
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("clone the repo"))
    assert env.s.decided == [("a9", "allow_once")]
    final = _last_body_text(env.tg)
    assert "已自动审批（仅这一次）" in final


def test_tg_status_shows_allow_once_toggle(env, capsys):
    import argparse
    tgbot.write_private_json(tgbot.state_path(), {"auto_allow_once": "false"})
    tgbot.cmd_tg_status(argparse.Namespace(offline=True))
    assert json.loads(capsys.readouterr().out)["auto_allow_once"] is False
    tgbot.write_private_json(tgbot.state_path(), {"auto_allow_once": "on"})
    tgbot.cmd_tg_status(argparse.Namespace(offline=True))
    assert json.loads(capsys.readouterr().out)["auto_allow_once"] is True


# -- files in ------------------------------------------------------------------------------
def test_photo_upload_goes_to_system_files_and_muse(env):
    env.tg.files["F1"] = b"\x89PNGdata"
    env.bot.handle_update(msg(caption="what is this?", photo=[{"file_id": "small"},
                                                              {"file_id": "F1", "file_size": 8}]))
    (path, data), = env.s.fs.items()
    assert path.startswith("telegram-inbox/") and path.endswith(".jpg") and data == b"\x89PNGdata"
    sid, text = env.s.sent_texts[-1]
    assert text.startswith("what is this?") and path in text


def test_document_upload_without_caption(env):
    env.tg.files["D1"] = b"hello"
    env.bot.handle_update(msg(document={"file_id": "D1", "file_name": "my notes.txt", "mime_type": "text/plain"}))
    path = next(iter(env.s.fs))
    assert path.endswith("-my_notes.txt")
    assert path in env.s.sent_texts[-1][1]


# -- /stop ------------------------------------------------------------------------------
def test_stop_during_turn(env):
    def script(sid):
        return [ts("running"),
                json.dumps({"event": "delta.text_append", "payload": {"message_id": "x", "text": "counting 1 2"}}),
                lambda: env.bot.handle_update(msg("/stop")),
                ts("cancelled")]
    env.s.script = script
    env.bot.handle_update(msg("count to 100"))
    assert env.s.cancels == [{}]
    assert any("已停止 Muse 的当前任务" in (t or "") for t in env.tg.texts())
    assert any("⏹ 已停止。" in (p.get("text") or "") for p in env.tg.sent("sendMessage"))


def test_stop_in_side_chat_and_idle(env):
    env.bot.set_chat(OWNER, "T7", "side", thread_id=42)
    env.bot.handle_update(topic_msg("/stop"))
    assert env.s.cancels == [{"session_id": "T7"}]


def test_queue_while_busy(env):
    import threading

    bot = env.bot
    original = tgbot.Turn(bot, OWNER, "T6", "main chat", thread_id=42)
    original.profile = bot.profile
    bot.register_turn(original)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    dispatched = []

    def run_turn(chat_id, text, t_recv, profile, cfg, session_id, title):
        turn = tgbot.Turn(bot, chat_id, session_id, title)
        turn.profile = profile
        bot.register_turn(turn)
        dispatched.append((turn, text, profile, session_id, title))
        if len(dispatched) == 2:
            started.set()
        release.wait(5)
        turn.finished = True
        bot.unregister_turn(turn)
        if len([t for t, *_ in dispatched if t.finished]) == 2:
            finished.set()

    bot.set_chat(OWNER, "T7", "bound chat", thread_id=42)
    env.bot.run_turn = run_turn
    bot.handle_update(topic_msg("interjection one"))
    bot.handle_update(topic_msg("interjection two"))
    assert started.wait(5)
    assert len(dispatched) == 2 and not bot.queues[(OWNER, 42)]
    assert bot.turns[(OWNER, 42)] is dispatched[-1][0]
    assert all(item[3:] == ("T7", "bound chat") for item in dispatched)
    assert original in bot.inflight_turns
    release.set()
    assert finished.wait(5)
    assert bot.active_turn(OWNER, 42) is original
    bot.unregister_turn(original)


# -- profiles --------------------------------------------------------------------------------
def test_profile_switch(env):
    work = cli.profile_paths("work")
    os.makedirs(work["dir"], mode=0o700)
    open(work["cookies"], "w").write("hatch_sess=x")
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0.3
    env.bot.auth_problem(AuthError("expired"))
    env.bot.handle_update(msg("/profile"))
    assert "✓ default（未登录）" in env.tg.buttons() and "work" in env.tg.buttons()
    press(env, "work")
    assert cli.PROFILE == "work" and env.bot.state["profile"] == "work"
    assert env.bot.chat_state(OWNER)["session_id"] is None
    deadline = time.monotonic() + 0.35
    assert _wait_until(lambda: time.monotonic() >= deadline)
    assert not any("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts())
    # telegram.json stays in the profile it was set up in
    assert os.path.exists(tgbot.config_path(env.bot.home)) and env.bot.home != cli.CONFIG_DIR
    saved = json.load(open(tgbot.state_path(env.bot.home)))
    assert saved["profile"] == "work"


# -- misc commands ------------------------------------------------------------------------------
def test_ideas_execute_button(env):
    env.bot.handle_update(msg("/ideas"))
    press(env, "▶️ 执行")
    assert env.s.idea_execs == [{"ideaCardId": "i1", "mode": "full"}]


def test_fs_commands(env):
    env.s.fs["notes.md"] = b"# hi\n" + b"x" * 5000
    env.bot.handle_update(msg("/fs ls"))
    assert "notes.md" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/fs cat notes.md"))
    assert env.tg.docs[-1]["name"] == "notes.md"            # long -> document
    env.bot.handle_update(msg("/fs rm notes.md"))
    assert "notes.md" in env.s.fs                          # nothing deleted before confirming
    press(env, "🗑 确认删除")
    assert "notes.md" not in env.s.fs


def test_feed_goals_status_unread(env):
    env.bot.handle_update(msg("/feed"))
    assert "News &lt;b&gt;" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/goals"))
    assert "Run 5k" in env.tg.sent()[-1]["text"]
    env.bot.handle_update(msg("/status"))
    t = env.tg.sent()[-1]["text"]
    assert "vm-test" in t and "自动审批：开启（总是允许）" in t
    env.bot.handle_update(msg("/nosuch"))
    assert "未知命令" in env.tg.sent()[-1]["text"]


def test_files_command_downloads(env):
    env.s.add(None, "message.assistant", "here", data={"videos": [{"path": "sandbox://workspace/v.mp4"}]})
    env.bot.handle_update(msg("/files"))
    press(env, "📥 v.mp4")
    assert env.tg.docs[-1]["name"] == "v.mp4" and env.tg.docs[-1]["data"].startswith(b"FILE:")


def test_update_runs_upgrade_then_restarts(env, monkeypatch):
    ran = []
    monkeypatch.setattr(tgbot.subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or types.SimpleNamespace(returncode=0, stdout="ok", stderr=""))
    restarted = []
    env.bot.restart_hook = lambda: restarted.append(True)
    env.bot.handle_update(msg("/update"))
    assert ran and restarted


# -- background notifications -------------------------------------------------------------------
def test_background_messages_forwarded_once(env):
    env.bot.check_background(None)                       # first look: sets the watermark only
    assert not env.tg.sent()
    env.s.add(None, "message.assistant", "scheduled report ready")
    env.s.add(None, "message.assistant", "still writing", status=None)
    env.bot.check_background(None)
    assert "scheduled report ready" in env.tg.sent()[-1]["text"]
    env.bot.check_background(None)
    assert len(env.tg.sent()) == 1
    env.s.events[None][-1]["payload"]["status"] = "completed"
    env.bot.check_background(None)
    assert "still writing" in env.tg.sent()[-1]["text"] and len(env.tg.sent()) == 2


def test_background_forwards_completed_replies_and_pushes(env):
    env.bot.check_background(None)
    env.s.add(None, "message.assistant", "valid reply")
    env.s.add(None, "message.assistant", "proactive", reply_to_message_id="m102")
    env.s.add(None, "message.assistant", "interrupted draft", status="interrupted")
    env.bot.check_background(None)
    texts = [p.get("text", "") for p in env.tg.sent()]
    assert sum("valid reply" in text for text in texts) == 1
    # A proactive push that lands between turns has no other path: forward it
    # once (the ledger prevents a repeat), but never an unfinished draft.
    assert sum("proactive" in text for text in texts) == 1
    assert not any("interrupted draft" in text for text in texts)
    env.bot.check_background(None)
    texts = [p.get("text", "") for p in env.tg.sent()]
    assert sum("proactive" in text for text in texts) == 1


def test_background_skips_busy_session(env):
    env.bot.check_background(None)
    env.s.add(None, "message.assistant", "turn reply")
    env.bot.turns[OWNER] = tgbot.Turn(env.bot, OWNER, None, "main chat")
    env.bot.check_background(None)
    assert not env.tg.sent()


def test_auth_expiry_notified_once(env):
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0

    def broken(cfg):
        raise AuthError("auth/check -> 401 (cookies expired? re-export)")
    env.bot.muse.connector = broken
    env.bot.handle_update(msg("/status"))
    env.bot.handle_update(msg("/unread"))
    texts = env.tg.texts()
    assert sum("<b>muse.ai 登录已过期</b>" in t for t in texts) == 1
    env.bot.muse.connector = env.s.connect
    env.bot.handle_update(msg("/unread"))
    assert any("登录已恢复" in t for t in env.tg.texts())


def test_auth_blip_is_suppressed_after_debounce_window(env):
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0.08
    env.bot.auth_problem(AuthError("expired"))
    assert not env.bot.state.get("auth_broken")
    env.bot.auth_ok()
    deadline = time.monotonic() + 0.12
    assert _wait_until(lambda: time.monotonic() >= deadline)
    assert not env.bot.state.get("auth_broken")
    assert not any("登录已过期" in t or "登录已恢复" in t for t in env.tg.texts())


def test_persistent_auth_expiry_notifies_once_despite_repeated_errors(env):
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0.08
    err = AuthError("expired")
    env.bot.auth_problem(err)
    assert not env.bot.state.get("auth_broken")
    state_file = tgbot.state_path(env.bot.home)
    assert not os.path.exists(state_file) or not json.load(open(state_file)).get("auth_broken")
    env.bot.auth_problem(err)
    assert _wait_until(lambda: sum("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts()) == 1
                       and env.bot.state.get("auth_broken"))
    env.bot.auth_problem(err)
    assert sum("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts()) == 1
    assert env.bot.state["auth_broken"]
    assert json.load(open(tgbot.state_path(env.bot.home)))["auth_broken"]


def test_auth_recovery_notice_requires_sent_expiry(env):
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0.08
    env.bot.auth_ok()
    assert not any("登录已恢复" in t for t in env.tg.texts())
    env.bot.auth_problem(AuthError("expired"))
    assert _wait_until(lambda: sum("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts()) == 1
                       and env.bot.state.get("auth_broken"))
    env.bot.auth_ok()
    env.bot.auth_ok()
    assert _wait_until(lambda: sum("登录已恢复" in t for t in env.tg.texts()) == 1)
    assert sum("登录已恢复" in t for t in env.tg.texts()) == 1


def test_auth_problem_after_recovery_starts_new_debounce_cycle(env):
    from muse_cli.gateway import AuthError

    env.bot.auth_notice_delay = 0.08
    err = AuthError("expired")
    env.bot.auth_problem(err)
    assert _wait_until(lambda: sum("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts()) == 1
                       and env.bot.state.get("auth_broken"))
    env.bot.auth_ok()
    assert _wait_until(lambda: not env.bot.state.get("auth_broken"))
    env.bot.auth_problem(err)
    assert _wait_until(lambda: sum("<b>muse.ai 登录已过期</b>" in t for t in env.tg.texts()) == 2
                       and env.bot.state.get("auth_broken"))
    assert env.bot.state["auth_broken"]


def test_turn_auth_error_shows_login_expired(env):
    """AuthError inside a turn's wait must reach run_turn's AuthError
    branch (login-expired message), not be swallowed as a 124 timeout
    turn-end. Drives the real _follow -> cli.run_wait path with a
    connector whose stream fails auth after delivery."""
    from muse_cli.gateway import AuthError

    class AuthFailGateway(FakeGateway):
        def subscribe_raw(self, method, body=None, on_record=None, should_stop=None, **kw):
            raise AuthError("auth/check -> 401 (cookies expired? re-export)")

    def broken(cfg):
        return AuthFailGateway(env.s)
    env.bot.muse.connector = broken
    env.bot.handle_update(msg("hello"))
    texts = env.tg.texts()
    assert any("登录已过期" in t for t in texts)
    assert not any("timed out" in t for t in texts)


def test_login_keeps_chatting_and_only_consumes_valid_cookie_message(env):
    env.bot.handle_update(msg("/login"))
    env.bot.handle_update(msg("帮我整理一下这周的周报"))
    assert env.s.sent_texts == [(None, "帮我整理一下这周的周报")]
    assert len(env.tg.sent("deleteMessage")) == 1   # the turn's separate status bubble
    env.bot.handle_update(msg("hatch_sess="))
    assert len(env.tg.sent("deleteMessage")) == 1
    assert len(env.s.sent_texts) == 1
    assert "登录信息无效" in env.tg.texts()[-1]


@pytest.mark.parametrize("cancel", [False, True])
def test_cancelled_or_expired_login_cannot_forward_credentials(env, monkeypatch, cancel):
    env.bot.handle_update(msg("/login"))
    if cancel:
        env.bot.handle_update(msg("/cancel"))
    else:
        deadline = env.bot.login_request[1]
        monkeypatch.setattr(tgbot.time, "monotonic", lambda: deadline + 1)
    env.bot.handle_update(msg("hatch_sess=fixture"))
    assert not env.s.sent_texts and not env.tg.sent("deleteMessage")
    assert not os.path.exists(cli.COOKIES_FILE)
    assert "/login" in env.tg.texts()[-1]


@pytest.mark.parametrize("filename", ["cookies.txt", "export.txt"])
def test_login_document_and_regular_attachment(env, filename):
    env.bot.handle_update(msg("/login"))
    env.tg.files["notes"] = b"notes"
    env.bot.handle_update(msg(document={"file_id": "notes", "file_name": "notes.txt"}))
    assert len(env.s.sent_texts) == 1
    env.tg.files["login"] = b"#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t0\thatch_sess\tfixture"
    update = msg(document={"file_id": "login", "file_name": filename})
    env.bot.handle_update(update)
    assert len(env.s.sent_texts) == 1
    deleted = env.tg.sent("deleteMessage")
    assert len(deleted) == 2  # turn status bubble and the consumed cookie document
    assert update["message"]["message_id"] in {p["message_id"] for p in deleted}
    assert "登录验证成功" in env.tg.texts()[-1]


def test_missing_status_bubble_still_delivers_reply(env, monkeypatch):
    call = env.tg.call

    def fail_bubble(method, **params):
        if method == "sendMessage" and params.get("text") == "⏳ 正在发送给 Muse…":
            raise TelegramError(method, 503, "temporarily unavailable")
        return call(method, **params)

    monkeypatch.setattr(env.tg, "call", fail_bubble)
    env.bot.handle_update(msg("你好"))
    assert env.s.sent_texts == [(None, "你好")]
    assert env.tg.texts()[-1] == "pong"
    assert not env.tg.sent("editMessageText")


def test_reply_delivery_never_edits_a_placeholder(env, monkeypatch):
    def fail_edit(chat_id, message_id, text, markup=None):
        raise AssertionError("reply delivery must not edit a message")

    monkeypatch.setattr(env.bot, "edit", fail_edit)
    env.bot.deliver_reply(OWNER, "full reply")
    assert env.tg.texts() == ["full reply"]
    assert not env.tg.sent("editMessageText")


def test_markup_expansion_preserves_formatting_and_all_text(env):
    text = "**" + "<" * 2400 + "**"
    env.bot.send_md(OWNER, text)
    sent = env.tg.sent()[-1]
    assert sent["parse_mode"] == "HTML" and sent["text"] == "<b>" + "&lt;" * 2400 + "</b>"
    env.tg.html_fails = 1
    env.bot.edit(OWNER, 1, text)
    assert env.tg.sent("editMessageText")[-1]["text"] == "<" * 2400


@pytest.mark.parametrize(("reply", "asks"), [
    ("I fixed it. Let me know if you need anything else.", False),
    ("You should install the update.", False),
    ("请确认时间。\n\n时间已确认，任务已完成。", False),
    ("如果你需要我帮忙，随时告诉我。", False),
    ("需要我继续吗", True), ("要不要继续", True), ("已准备好。请确认后再继续。", True),
])
def test_only_closing_questions_show_answer_buttons(env, reply, asks):
    env.s.reply = reply
    env.bot.handle_update(msg("检查"))
    assert ("👍 是" in env.tg.buttons()) == asks
    assert reply in env.tg.texts()[-1]


def test_sticker_and_cat_directory_explain_next_step(env):
    env.bot.handle_update(msg(sticker={"file_id": "sticker"}))
    assert "暂不支持贴纸" in env.tg.texts()[-1]
    env.bot.handle_update(msg("/fs cat folder"))
    assert "这是文件夹" in env.tg.texts()[-1]
    assert not env.s.sent_texts


def test_cookies_via_login(env):
    env.bot.handle_update(msg("/login"))
    env.bot.handle_update(msg("hatch_sess=abc; other=1"))
    assert open(cli.COOKIES_FILE).read().strip() == "hatch_sess=abc; other=1"
    assert stat.S_IMODE(os.stat(cli.COOKIES_FILE).st_mode) == 0o600
    assert env.tg.sent("deleteMessage")
    assert "登录验证成功" in env.tg.sent()[-1]["text"]


def test_invalid_candidate_cookies_do_not_replace_working_login(env):
    from muse_cli.gateway import AuthError

    with open(cli.COOKIES_FILE, "w") as f:
        f.write("hatch_sess=working")

    def reject_candidate(cfg):
        raise AuthError("candidate cookies rejected")

    env.bot.muse.connector = reject_candidate
    env.bot.handle_update(msg("/login"))
    env.bot.handle_update(msg("hatch_sess=invalid"))
    assert open(cli.COOKIES_FILE).read() == "hatch_sess=working"


def test_queued_message_keeps_enqueue_time_profile_and_session(env, monkeypatch):
    bot = env.bot
    bot.set_chat(OWNER, "original-session", "Original title", thread_id=42)
    profile = bot.profile
    dispatched = []

    def capture(chat_id, text, t_recv=None, profile=None, cfg=None, session_id=None, title=None):
        dispatched.append((profile, session_id, title, text))

    monkeypatch.setattr(bot, "run_turn", capture)
    drain = bot._drain
    monkeypatch.setattr(bot, "_drain", lambda chat_id: None)
    with bot.route_context(OWNER, 42):
        bot.enqueue(OWNER, ("text", "queued text", 123.0))
    monkeypatch.setattr(bot, "_drain", drain)
    bot.set_chat(OWNER, "later-session", "Later title", thread_id=42)
    bot._drain((OWNER, 42))
    assert dispatched == [(profile, "original-session", "Original title", "queued text")]


def test_poll_loop_survives_bad_update(env, monkeypatch):
    ups = [{"update_id": 10, "message": {"message_id": 1, "from": {"id": OWNER},
                                          "chat": {"id": OWNER, "type": "private"},
                                          "text": "/help"}},
           {"update_id": 11, "message": {"from": {"id": OWNER}}},            # malformed
           {"update_id": 12, "message": {"message_id": 2, "from": {"id": OWNER},
                                          "chat": {"id": OWNER, "type": "private"},
                                          "text": "/help"}}]
    real = env.tg.call
    env.tg.call = lambda method, **p: ups if method == "getUpdates" else real(method, **p)
    off, hint = env.bot.poll_once(None)
    assert off == 13 and hint == 0
    assert len(env.tg.sent()) == 2
    assert json.load(open(tgbot.state_path()))["offset"] == 13

    def down(method, **p):
        raise ConnectionError("network down")
    env.tg.call = down
    assert env.bot.poll_once(13) == (13, -1)


# -- setup and service ----------------------------------------------------------------------
class TTYless(io.StringIO):
    def isatty(self):
        return False


def test_setup_writes_private_config_and_pairs(home, capsys):
    os.remove(tgbot.config_path())
    tg = FakeTelegram()
    args = types.SimpleNamespace(allow=None, no_pair=False, pair_timeout=5)
    tgbot.cmd_tg_setup(args, stdin=TTYless(TOKEN + "\n"), api_factory=lambda t: tg,
                       pair_fn=lambda api, code, timeout: 4242)
    path = tgbot.config_path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    conf = json.load(open(path))
    assert conf["token"] == TOKEN and conf["owner_id"] == 4242 and conf["allowed_user_ids"] == [4242]
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err
    assert "/start " in out.out
    assert any(m == "setMyCommands" for m, _ in tg.calls)


def test_setup_allow_skips_pairing(home):
    tg = FakeTelegram()
    args = types.SimpleNamespace(allow=[7, 8], no_pair=False, pair_timeout=5)

    def no_pair(*a, **k):
        raise AssertionError("should not pair")
    tgbot.cmd_tg_setup(args, stdin=TTYless("999:" + "B" * 35 + "\n"), api_factory=lambda t: tg, pair_fn=no_pair)
    conf = json.load(open(tgbot.config_path()))
    assert conf["owner_id"] == 7 and conf["allowed_user_ids"] == [7, 8]


def test_token_is_not_a_cli_argument():
    with pytest.raises(SystemExit):
        cli.main(["telegram", "setup", "--token", TOKEN])


def test_pairing_matches_code_only():
    tg = FakeTelegram()
    batches = [[{"update_id": 1, "message": {"text": "/start 000000", "from": {"id": 5}, "chat": {"id": 5}}},
                {"update_id": 2, "message": {"text": "/start 123456", "from": {"id": 9}, "chat": {"id": 9}}}]]

    def call(method, **p):
        tg.calls.append((method, p))
        if method == "getUpdates":
            return batches.pop(0) if p.get("offset") != -1 and batches else []
        return {"message_id": 1}
    tg.call = call
    assert tgbot.pair(tg, "123456", timeout=5) == 9


def test_systemd_unit_text():
    u = tgbot.service_unit("/root/.local/bin/muse-cli", "no.0", False, "/root", "/root/.local/bin:/usr/bin",
                           user="root")
    assert "ExecStart=/root/.local/bin/muse-cli --profile no.0 telegram run" in u
    assert "Restart=always" in u and "User=root" in u and "WantedBy=multi-user.target" in u
    assert "Environment=HOME=/root" in u
    d = tgbot.service_unit("/x/muse-cli", "default", True, "/home/u", "/usr/bin")
    assert "ExecStart=/x/muse-cli telegram run" in d and "WantedBy=default.target" in d and "User=" not in d
    assert tgbot.service_name("default") == "muse-telegram.service"
    assert tgbot.service_name("no.0") == "muse-telegram-no.0.service"


def test_install_service_dry_run(home, capsys):
    cli.main(["telegram", "install-service", "--dry-run"])
    out = capsys.readouterr().out
    assert "telegram run" in out and "Restart=always" in out


def test_watch_lines_batched(env):
    env.bot.state["watch"] = True
    env.bot.watch_event({"event": "delta.tool_start", "payload": {"tool_name": "browser"}})
    env.bot.watch_event({"event": "delta.text_append", "payload": {"text": "noise"}})
    env.bot.flush_watch(force=True)
    assert env.tg.sent()[-1]["text"] == "🔧 browser"
    env.bot.flush_watch(force=True)
    assert len(env.tg.sent()) == 1


def test_threaded_turn_and_commands(home):
    """The real (non-sync) path: worker thread per chat, command pool, ticker."""
    import time as _t
    server, tg = Server(), FakeTelegram()
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=server.connect))
    bot.edit_interval = 0
    bot.ensure_monitors = lambda restart=False: None      # no live subscriptions in tests
    bot.handle_update(msg("ping"))
    bot.handle_update(msg("/help"))
    deadline = _t.time() + 10
    while _t.time() < deadline and (bot.turns or bot.workers or bot.queues[OWNER]):
        _t.sleep(0.05)
    bot.pool.shutdown(wait=True)
    assert server.sent_texts == [(None, "ping")]
    assert any(p.get("text") == "pong" for p in tg.sent("sendMessage"))
    assert any("Telegram 上的 Muse" in (t or "") for t in tg.texts())


def test_cli_stop_calls_chat_cancel(home, monkeypatch, capsys):
    server = Server()
    monkeypatch.setattr(cli, "connect", server.connect)
    cli.main(["stop", "--thread", "T1"])
    assert server.cancels == [{"session_id": "T1"}]
    assert json.loads(capsys.readouterr().out) == {"cancelled": True}


def _pair_with(msgs, code="530029"):
    tg = FakeTelegram()
    batches = [[{"update_id": i + 1, "message": m} for i, m in enumerate(msgs)]]

    def call(method, **p):
        tg.calls.append((method, p))
        if method == "getUpdates":
            return batches.pop(0) if p.get("offset") != -1 and batches else []
        return {"message_id": 1}
    tg.call = call
    return tgbot.pair(tg, code, timeout=1, sleep=lambda s: None)


def test_pairing_accepts_pasted_link_and_bare_code():
    pasted = {"text": "https://t.me/musecli_bot\n/start 530029", "from": {"id": 7},
              "chat": {"id": 7, "type": "private"}}
    assert _pair_with([pasted]) == 7
    bare = {"text": "530029", "from": {"id": 8}, "chat": {"id": 8, "type": "private"}}
    assert _pair_with([bare]) == 8


def test_pairing_rejects_groups_and_partial_codes():
    group = {"text": "/start 530029", "from": {"id": 7}, "chat": {"id": -1, "type": "group"}}
    partial = {"text": "/start 5300291", "from": {"id": 8}, "chat": {"id": 8, "type": "private"}}
    assert _pair_with([group, partial]) is None


# -- turn-end detection (regressions: 0.5.1 "已排队" forever) ---------------------------------
def _wait_env(home):
    server = Server()
    assert server.add(None, "message.user", "hi")["seq"] == 101
    return server


def test_run_wait_fast_turn_finished_before_subscribe(home):
    """The reply landed and the task completed before we subscribed: the replay
    shows only "completed". 0.5.1 ignored it (never saw running) and hung."""
    import time as _t
    server = _wait_env(home)
    server.add(None, "message.assistant", "Hi Boss. What are we working on next?")
    server.script = lambda sid: [ts("completed"), "IDLE"]
    t0 = _t.time()
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False, recheck_after=60)
    assert _t.time() - t0 < 2
    assert res["outcome"] == "needs_input" and res["final_text"].startswith("Hi Boss")


def test_run_wait_stale_completed_without_reply_keeps_waiting(home):
    server = _wait_env(home)

    def script(sid):
        return [ts("completed"), ts("running"), lambda: server.add(None, "message.assistant", "done!"),
                ts("completed")]
    server.script = script
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False)
    assert res["outcome"] == "done" and res["final_text"] == "done!" and server.subscribes == 1


def test_run_wait_watchdog_rechecks_a_silent_stream(home):
    """The completion event never arrives on the open subscription: after
    recheck_after seconds of silence the server state is re-read."""
    import time as _t
    server = _wait_env(home)
    calls = []

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running"), lambda: server.add(None, "message.assistant", "pong"), "IDLE"]
        return [ts("completed")]
    server.script = script
    t0 = _t.time()
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False, recheck_after=0.2)
    assert res["outcome"] == "done" and res["final_text"] == "pong"
    assert len(calls) == 2 and _t.time() - t0 < 3


def test_run_wait_resubscribes_when_stream_ends(home):
    server = _wait_env(home)
    calls = []

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running")]           # stream closed by the server mid-turn
        return [ts("running"), lambda: server.add(None, "message.assistant", "ok"), ts("completed")]
    server.script = script
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False)
    assert res["outcome"] == "done" and len(calls) == 2


def test_run_wait_survives_subscription_errors(home):
    server = _wait_env(home)
    calls = []

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("socket closed")
        return [ts("running"), lambda: server.add(None, "message.assistant", "ok"), ts("completed")]
    server.script = script
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False)
    assert res["outcome"] == "done"


def test_run_wait_recheck_hook(home):
    """recheck() (the bot's queue self-heal) re-reads the server immediately."""
    server = _wait_env(home)
    calls, asked = [], [True]

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running"), lambda: server.add(None, "message.assistant", "x"), "IDLE"]
        return [ts("completed")]
    server.script = script

    def recheck():
        if asked and calls:
            asked.pop()
            return True
        return False
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False, recheck=recheck, recheck_after=60)
    assert res["outcome"] == "done" and len(calls) == 2


def test_bot_fast_reply_turn_ends(env):
    """Muse answered before the bot subscribed (main chat, short reply)."""
    def script(sid):
        if not any(e["event_name"] == "message.assistant" and e["seq"] > 101
                   for e in env.s.events[sid]):
            env.s.add(sid, "message.assistant", "Hi Boss. What are we working on next?")
        return [ts("completed"), "IDLE"]
    env.s.script = script
    import time as _t
    t0 = _t.time()
    env.bot.handle_update(msg("hi"))
    assert _t.time() - t0 < 3
    final = _last_body_text(env.tg)
    assert final.startswith("Hi Boss") and "online" not in final and "任务已运行" not in final
    assert not env.bot.turns and not env.bot.workers


def test_question_turn_then_followup_is_delivered(env):
    """A turn that ends with a question is over: the next message is sent,
    not queued, and its own turn ends."""
    env.s.reply = "Boss muốn test foreground trước hay cài service luôn?"
    env.bot.handle_update(msg("set it up"))
    assert "Muse 需要你回答" in _last_body_text(env.tg)
    assert env.tg.buttons()
    def fast(sid):    # the follow-up is answered before the bot subscribes
        if env.s.events[sid][-1]["event_name"] == "message.user":
            env.s.add(sid, "message.assistant", "Hi Boss.")
        return [ts("completed"), "IDLE"]
    env.s.script = fast
    import time as _t
    t0 = _t.time()
    env.bot.handle_update(msg("hi"))
    assert _t.time() - t0 < 3
    assert [t for _s, t in env.s.sent_texts] == ["set it up", "hi"]
    assert not any("已排队" in (t or "") for t in env.tg.texts())
    assert _last_body_text(env.tg) == "Hi Boss."
    assert not env.bot.turns


def test_finished_turn_still_cleaning_up_does_not_say_queued(env):
    """0.5.1 said "已排队" while the worker was still sending files of a turn
    that had already ended."""
    t = tgbot.Turn(env.bot, OWNER, None, "main chat")
    t.finished = True
    env.bot.turns[OWNER] = t
    env.bot.workers[OWNER] = object()
    env.bot.handle_update(msg("next"))
    assert not any("已排队" in (x or "") for x in env.tg.texts())
    assert [j[:2] for j in env.bot.queues[OWNER]] == [("text", "next")]


def test_interjection_dispatches_while_another_turn_is_active(env):
    t = tgbot.Turn(env.bot, OWNER, None, "main chat")
    env.bot.turns[OWNER] = t
    env.bot.workers[OWNER] = object()
    dispatched = []
    env.bot._start_turn_job = lambda chat_id, job: dispatched.append((chat_id, job))
    env.bot.handle_update(msg("Bạn là models gì"))
    assert len(dispatched) == 1
    assert dispatched[0][0] == OWNER
    assert dispatched[0][1][:2] == ("text", "Bạn là models gì")
    assert not t.recheck_requested
    assert not env.bot.queues[OWNER]
    assert not any("已排队" in (x or "") for x in env.tg.texts())


def test_busy_turn_does_not_queue_or_recheck_an_interjection(env):
    t = tgbot.Turn(env.bot, OWNER, None, "main chat")
    env.bot.turns[OWNER] = t
    env.bot.workers[OWNER] = object()
    dispatched = []
    env.bot._start_turn_job = lambda chat_id, job: dispatched.append((chat_id, job))
    env.bot.handle_update(msg("second"))
    assert [job[1] for _chat, job in dispatched] == ["second"]
    assert not t.recheck_requested
    assert not env.bot.queues[OWNER]
    assert not any("已排队" in (x or "") for x in env.tg.texts())


def test_threaded_interjection_reaches_muse_without_waiting_for_active_turn(home, monkeypatch):
    """A new message reaches Muse immediately while its predecessor is still active."""
    import threading
    import time as _t
    monkeypatch.setattr(tgbot, "WATCHDOG", 120)
    server, tg = Server(), FakeTelegram()
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    release_second = threading.Event()
    scripts = []

    def script(sid):
        scripts.append(1)
        if len(scripts) == 1:
            def wait_for_second():
                first_started.set()
                release_first.wait(5)
            return [ts("running"), lambda: server.add(sid, "message.assistant", "Hi Boss."),
                    wait_for_second, ts("completed")]
        def finish_second():
            server.add(sid, "message.assistant", "I am Muse.")
            second_started.set()
            release_second.wait(5)
        return [ts("running"), finish_second, ts("completed")]

    server.script = script
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=server.connect))
    bot.edit_interval = 0
    bot.ensure_monitors = lambda restart=False: None
    try:
        bot.handle_update(msg("hi"))
        assert first_started.wait(3)
        bot.handle_update(msg("Bạn là models gì"))
        deadline = _t.time() + 3
        while _t.time() < deadline and not second_started.is_set():
            _t.sleep(0.01)
        assert second_started.is_set()
        assert [text for _sid, text in server.sent_texts] == ["hi", "Bạn là models gì"]
        assert len(bot.inflight_turns) == 2
        assert not any("已排队" in (x or "") for x in tg.texts())
    finally:
        release_first.set()
        release_second.set()
        for turn_thread in list(bot.turn_threads):
            turn_thread.join(timeout=5)
        for worker in list(bot.workers.values()):
            if worker:
                worker.join(timeout=5)
        bot.pool.shutdown(wait=True)
    assert not bot.inflight_turns


def test_turn_logging_is_useful_and_short(env, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="muse_cli.telegram")
    secret = "a very long private message that should not be logged in full " * 3
    env.bot.handle_update(msg(secret))
    logs = caplog.text
    assert "turn start" in logs and "turn end" in logs and "outcome=done" in logs
    assert "queue chat=" in logs and "dequeue chat=" in logs
    assert secret not in logs and secret[:24] in logs
    assert TOKEN not in logs


def test_status_shows_server_task_state(env):
    env.s.script = lambda sid: [ts("completed")]
    env.bot.handle_update(msg("/status"))
    assert "已完成" in env.tg.sent()[-1]["text"]


def test_resubscribed_stream_does_not_duplicate_text(env):
    t = tgbot.Turn(env.bot, OWNER, None, "main")
    for _ in range(2):   # the same message streamed again after a re-subscription
        t.on_event(json.dumps({"event": "delta.message_start", "payload": {"message_id": "a"}}))
        t.on_event(json.dumps({"event": "delta.text_append", "payload": {"message_id": "a", "text": "Hi"}}))
    assert list(t.parts.values()) == ["Hi"]
    assert t.body() == "Hi"


def _online():
    return json.dumps({"event": "agent.status", "payload": {"activity_code": "online",
                                                             "activity_text": "online", "is_thread": False}})


def test_run_wait_online_without_turn_end_rechecks_fast(home, monkeypatch):
    """Muse said "online" (idle) but the stream never carried the completed status
    (live case: the bot showed "⏳ online · 2m 41s")."""
    import time as _t
    monkeypatch.setattr(cli, "ONLINE_GRACE", 0.1)
    server = _wait_env(home)
    calls = []

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running"), lambda: server.add(None, "message.assistant", "OK"), _online(), "IDLE"]
        return [_online(), ts("completed")]
    server.script = script
    t0 = _t.time()
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False, recheck_after=60)
    assert res["outcome"] == "done" and res["final_text"] == "OK"
    assert len(calls) == 2 and _t.time() - t0 < 3


def test_keepalives_do_not_feed_the_watchdog(home):
    import time as _t
    server = _wait_env(home)
    calls = []
    ka = json.dumps({"event": "keepalive", "payload": {}})

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running"), lambda: server.add(None, "message.assistant", "x")] + \
                [lambda: _t.sleep(0.02), ka] * 100 + ["IDLE"]
        return [ts("completed")]
    server.script = script
    t0 = _t.time()
    code, res = cli.run_wait({}, None, 101, 30, require_running=True, connector=server.connect,
                             auto_approve=False, recheck_after=0.3)
    assert res["outcome"] == "done" and len(calls) == 2
    assert _t.time() - t0 < 1.5        # 100 keep-alives (2 s) did not hold off the watchdog


def test_online_status_label():
    ev_ = json.loads(_online())
    assert tgbot.status_from_event(ev_) == "⏳ Muse 正在收尾…"


def test_upload_failure_is_reported_not_silent(env):
    def boom(fn):
        raise ValueError("Data must be bytes and less or equal 65535 bytes in length")
    env.bot.muse.fs = boom
    env.tg.files["F9"] = b"x" * 70000
    env.bot.handle_update(msg(document={"file_id": "F9", "file_name": "big.bin"}))
    assert "上传到系统文件失败" in env.tg.sent()[-1]["text"]
    assert not env.s.sent_texts


# -- media Muse shows (delta.presentation), e.g. a generated image ------------------------------
DUCK = "sandbox://workspace/imagine_media/media-generation-duck-0-abc.webp"


def presentation(server, sid, path=DUCK, label="Ảnh vịt con", mime="image/webp", kind="image",
                 byte_len=None):
    """Add a delta.presentation like the real seq 4647 one."""
    if byte_len is None:
        byte_len = len(b"FILE:" + path.encode())
    seq = server.next_seq()
    key = {"image": "images", "video": "videos", "audio": "audios"}.get(kind, "files")
    e = {"seq": seq, "event_name": "delta.presentation", "payload": {
        "kind": kind, "display_text": label, "image_path": path.replace("sandbox://", ""),
        "fallback_text": f"![{label}]({path})\n",
        "data": {"fallback_text": f"![{label}]({path})\n", key: [{
            "byte_len": byte_len, "label": label, "mime": mime, "missing": False, "path": path,
            "variants": {"original": "https://vm.metaaivm.com/media/raw/" + path.replace("sandbox://", "")}}]}}}
    server.events.setdefault(sid, []).append(e)
    return e


def image_turn_script(env, before="Xong rồi, ảnh vịt con đây.", after="Một chú vịt con."):
    def script(sid):
        def finish():
            env.s.add(sid, "message.assistant", before)
            presentation(env.s, sid)
            env.s.add(sid, "message.assistant", after)
        return [ts("completed"), ts("running"), finish, ts("completed")]
    return script


def test_turn_with_image_presentation_sends_photo_once_in_order(env):
    env.s.script = image_turn_script(env)
    env.bot.handle_update(msg("Tạo ảnh con vịt bằng muse"))
    photos = [d for d in env.tg.docs if d["kind"] == "photo"]
    assert len(photos) == 1
    p = photos[0]
    assert p["name"].endswith(".webp") and p["caption"] == "Ảnh vịt con"
    assert p["data"] == b"FILE:" + DUCK.encode()
    # order: body before the image, the photo, then the text after it
    before = [c for c in env.tg.calls if c[0] in ("sendMessage", "editMessageText")
              and c[1].get("text") == "Xong rồi, ảnh vịt con đây."]
    assert before
    after = [c for c in env.tg.calls if c[0] == "sendMessage" and "Một chú vịt con" in c[1]["text"]]
    assert after and env.tg.calls.index(after[0]) > 0
    # nothing is sent again: the monitor sees the same events later
    env.bot.check_background(env.bot.chat_state(OWNER)["session_id"])
    env.bot.check_background(None)
    assert len([d for d in env.tg.docs if d["kind"] == "photo"]) == 1
    assert env.s.downloads == [DUCK]


def test_photo_sent_between_texts_order(env):
    order = []
    orig_send_file = env.tg.send_file

    def send_file(*a, **kw):
        order.append("photo")
        return orig_send_file(*a, **kw)
    orig_call = env.tg.call

    def call(method, **p):
        if method == "sendMessage" and "Một chú" in (p.get("text") or ""):
            order.append("after")
        if method in ("sendMessage", "editMessageText") and p.get("text") == "Xong rồi, ảnh vịt con đây.":
            order.append("before")
        return orig_call(method, **p)
    env.tg.send_file, env.tg.call = send_file, call
    env.s.script = image_turn_script(env)
    env.bot.handle_update(msg("duck"))
    assert order == ["before", "photo", "after"]


def test_blocked_media_does_not_block_final_reply_poll_or_next_turn(env):
    import threading

    bot = tgbot.Bot(env.tg, muse=tgbot.Muse(connector=env.s.connect), sync=False)
    bot.edit_interval = 0
    upload_started, release_upload, upload_finished = (threading.Event() for _ in range(3))
    first_reply, second_reply = threading.Event(), threading.Event()
    orig_send_file, orig_call = env.tg.send_file, env.tg.call

    def blocked_send_file(*args, **kwargs):
        upload_started.set()
        assert release_upload.wait(5)
        result = orig_send_file(*args, **kwargs)
        upload_finished.set()
        return result

    def observed_call(method, **params):
        result = orig_call(method, **params)
        if method == "sendMessage":
            if params.get("text") == "first answer":
                first_reply.set()
            elif params.get("text") == "second answer":
                second_reply.set()
        return result

    env.tg.send_file, env.tg.call = blocked_send_file, observed_call
    subscriptions = []

    def script(sid):
        subscriptions.append(sid)
        if len(subscriptions) == 1:
            def first_turn():
                presentation(env.s, sid)
                env.s.add(sid, "message.assistant", "first answer")
            return [ts("completed"), ts("running"), first_turn, ts("completed")]

        def second_turn():
            env.s.add(sid, "message.assistant", "second answer")
        return [ts("completed"), ts("running"), second_turn, ts("completed")]

    env.s.script = script
    try:
        bot.handle_update(msg("first"))
        assert upload_started.wait(1)
        assert bot.poll_once(0) == (0, 0)
        assert first_reply.wait(1)

        bot.handle_update(msg("second"))
        assert second_reply.wait(1)
    finally:
        release_upload.set()
    assert upload_finished.wait(1)


def test_image_only_turn_and_question_buttons_after_it(env):
    def script(sid):
        def finish():
            presentation(env.s, sid)
            env.s.add(sid, "message.assistant", "Bạn có muốn thêm một ảnh nữa không?")
        return [ts("completed"), ts("running"), finish, ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("duck"))
    assert len(env.tg.docs) == 1
    assert env.tg.texts()[-1].startswith("Bạn có muốn") and "Muse 需要你回答" in env.tg.texts()[-1]
    assert env.tg.buttons()


def test_monitor_forwards_background_image_once(env):
    env.bot.check_background(None)                       # first look: watermark only
    env.s.add(None, "message.assistant", "Here is your daily picture")
    presentation(env.s, None, path="sandbox://workspace/imagine_media/daily.webp", label="Daily")
    env.bot.check_background(None)
    assert "daily picture" in env.tg.sent()[-1]["text"]
    assert [d["name"] for d in env.tg.docs] == ["daily.webp"] and env.tg.docs[0]["kind"] == "photo"
    env.bot.check_background(None)
    assert len(env.tg.docs) == 1 and len(env.s.downloads) == 1


def test_media_download_failure_sends_a_notice(env):
    env.s.download_error = True
    env.s.script = image_turn_script(env)
    env.bot.handle_update(msg("duck"))
    assert not env.tg.docs
    notice = [t for t in env.tg.texts() if t and "无法下载" in t]
    assert len(notice) == 1 and "Ảnh vịt con" in notice[0]
    assert "Một chú vịt con" in env.tg.texts()[-1]          # the turn still finishes


def test_monitor_download_failure_notice_once(env):
    env.s.download_error = True
    env.bot.check_background(None)
    presentation(env.s, None, label="Report chart", path="sandbox://workspace/c.png", mime="image/png")
    env.bot.check_background(None)
    env.bot.check_background(None)
    assert sum("无法下载" in (t or "") for t in env.tg.texts()) == 1


def test_media_kinds_and_size_limits(env):
    from muse_cli.telegram.tgapi import file_kind
    assert file_kind("a.webp", "image/webp", 500) == "photo"
    assert file_kind("a.webp", "image/webp", 11 * 1024 * 1024) == "document"
    assert file_kind("v.mp4", "video/mp4") == "video"
    assert file_kind("s.mp3", "audio/mpeg") == "audio"
    assert file_kind("x.gif", "image/gif") == "document"
    assert file_kind("r.pdf") == "document"
    env.bot.check_background(None)
    presentation(env.s, None, path="sandbox://workspace/big.mp4", label="Big video", mime="video/mp4",
                 kind="video", byte_len=80 * 1024 * 1024)
    presentation(env.s, None, path="sandbox://workspace/clip.mp4", label="Clip", mime="video/mp4",
                 kind="video")
    env.bot.check_background(None)
    assert any("超过 Telegram 的大小限制" in (t or "") and "Big video" in t for t in env.tg.texts())
    assert [(d["name"], d["kind"]) for d in env.tg.docs] == [("clip.mp4", "video")]


def test_rejected_photo_falls_back_to_document(env):
    def send_file(chat_id, filename, data, caption=None, kind="document", **params):
        if kind == "photo":
            raise TelegramError("sendPhoto", 400, "Bad Request: IMAGE_PROCESS_FAILED")
        env.tg.docs.append({"name": filename, "kind": kind, "caption": caption})
        return {"message_id": 1}
    env.tg.send_file = send_file
    env.s.script = image_turn_script(env)
    env.bot.handle_update(msg("duck"))
    assert [(d["name"].endswith(".webp"), d["kind"]) for d in env.tg.docs] == [(True, "document")]


def test_multipart_uses_real_content_type():
    body, _ = tgapi.multipart({"chat_id": 1}, "photo", "duck.webp", b"RIFF")
    assert b"Content-Type: image/webp" in body


# -- live status like the Muse app; no "Muse finished" ping -----------------------------------------
def _agent_status(text, emoji=None, code="working"):
    p = {"activity_code": code, "activity_text": text, "agent_id": "r", "is_thread": False,
         "message_id": "x"}
    if emoji:
        p["activity_emoji"] = emoji
    return json.dumps({"event": "agent.status", "payload": p})


def test_app_status_with_emoji_is_shown_live(env):
    """Real agent.status from the app: activity_emoji 🦆 + activity_text."""
    env.s.script = lambda sid: [
        ts("completed"), ts("running"), _agent_status("is working"),
        _agent_status("Updating plan", "🦆"),
        json.dumps({"event": "delta.tool_start", "payload": {"tool_name": "plan_update"}}),
        _agent_status("Creating image", "🎨"),
        lambda: env.s.add(None, "message.assistant", "pong"), ts("completed")]
    env.bot.handle_update(msg("go"))
    texts = env.tg.texts()
    assert any(t.startswith("⏳ Muse 正在处理 · ") for t in texts)
    assert any(t.startswith("🦆 正在更新计划 · ") for t in texts)
    assert any(t.startswith("🎨 正在生成图片 · ") for t in texts)
    # the app's status wins over our derived tool label
    assert not any(t.startswith("🔧") for t in texts)
    assert _last_body_text(env.tg) == "pong"


def test_tool_label_is_the_fallback_without_app_status(env):
    env.s.script = lambda sid: [
        ts("completed"), ts("running"),
        json.dumps({"event": "delta.tool_start", "payload": {"tool_name": "web_search"}}),
        lambda: env.s.add(None, "message.assistant", "done"), ts("completed")]
    env.bot.handle_update(msg("go"))
    assert any((t or "").startswith("🔧 web_search") for t in env.tg.texts())


def test_app_status_helper():
    assert tgbot.app_status({"activity_code": "working", "activity_emoji": "🦆",
                             "activity_text": "Planning ducks"}) == "🦆 Planning ducks"
    assert tgbot.app_status({"activity_code": "responding", "activity_text": "is responding"}) \
        == "⏳ Muse 正在回复"
    assert tgbot.app_status({"activity_code": "online", "activity_text": "online"}) == "⏳ Muse 正在收尾…"
    assert tgbot.app_status({"activity_code": "working"}) is None


def test_no_muse_finished_ping_after_long_turn(env):
    clock = [1000.0]
    env.bot.clock = lambda: clock[0]

    def script(sid):
        def slow():
            clock[0] += 600                    # a 10-minute turn
            env.s.add(sid, "message.assistant", "all done")
        return [ts("completed"), ts("running"), slow, ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("long job"))
    assert not any("Muse finished" in (t or "") for t in env.tg.texts())
    assert _last_body_text(env.tg) == "all done"
    assert len(env.tg.sent()) == 2                 # initial status and permanent reply


def _last_text_of(tg, mid):
    return tg.messages[mid].get("text")


def _last_body_text(tg):
    for method, params in reversed(tg.calls):
        text = params.get("text") or ""
        if (method in ("sendMessage", "editMessageText") and text
                and " · " not in text and not text.startswith("⏳ 正在发送给 Muse")):
            return text
    raise AssertionError("no body message was sent")


def test_no_stale_status_bubble(env):
    env.s.script = lambda sid: [ts("completed"), ts("running"), _agent_status("Thinking", "🤔"),
                                lambda: env.s.add(None, "message.assistant", "answer"), ts("completed")]
    env.bot.handle_update(msg("q"))
    assert env.tg.sent()[0]["text"] == "⏳ 正在发送给 Muse…"
    assert len(env.tg.messages) == 1               # only the reply remains after status deletion
    (mid,) = env.tg.messages
    assert _last_text_of(env.tg, mid) == "answer"


def test_image_first_turn_deletes_the_status_bubble(env):
    def script(sid):
        def finish():
            presentation(env.s, sid)
        return [ts("completed"), ts("running"), _agent_status("Creating image", "🎨"), finish,
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("duck"))
    deleted = [p for m, p in env.tg.calls if m == "deleteMessage"]
    assert [p["message_id"] for p in deleted] == [1]
    assert 1 not in env.tg.messages           # status removed after media delivery
    assert [d["kind"] for d in env.tg.docs] == ["photo"]


def test_status_edit_finishes_before_the_turn_closes(env):
    """A status edit racing turn completion cannot continue after the turn closes."""
    import threading
    t = tgbot.Turn(env.bot, OWNER, None, "main")
    env.bot.register_turn(t)
    env.bot.status_create(t, "⏳ Waiting…")
    t.status = "🔧 Working"
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow_edit(chat_id, mid, text, **_kw):
        calls.append(text)
        entered.set()
        release.wait(2)
    env.bot.edit_plain = slow_edit
    t.dirty = True
    th = threading.Thread(target=t.maybe_edit, kwargs={"force": True})
    th.start()
    entered.wait(2)
    done = []
    fin = threading.Thread(target=lambda: (t.finish(), done.append(1)))
    fin.start()
    fin.join(0.2)
    assert not done                       # finish() waits for the in-flight edit
    release.set()
    th.join(2)
    fin.join(2)
    assert done and t.finished
    t.dirty = True
    t.maybe_edit(force=True)              # nothing after finish
    assert len(calls) == 1
    env.bot._cleanup_turn_status(t)
    env.bot.unregister_turn(t)
    assert not env.bot.statuses


def test_replayed_online_before_the_turn_is_not_shown(env):
    online = json.dumps({"event": "agent.status", "payload": {"activity_code": "online",
                                                              "activity_text": "online"}})
    env.s.script = lambda sid: [online, ts("completed"), ts("running"), _agent_status("Planning ducks", "🦆"),
                                lambda: env.s.add(None, "message.assistant", "ok"), ts("completed")]
    env.bot.handle_update(msg("go"))
    statuses = [t for t in env.tg.texts() if " · " in (t or "")]
    assert statuses and not any("正在收尾" in t for t in statuses[:1])
    assert any(t.startswith("🦆 Planning ducks") for t in statuses)


# -- latency: media sent live mid-turn, shared warm connection ---------------------------------
def live_presentation(path=DUCK, label="Ảnh vịt con"):
    """The live chat.subscribe record (its seq is the stream's own counter)."""
    e = presentation(Server(), None, path=path, label=label)
    return json.dumps({"event": "delta.presentation", "payload": e["payload"], "seq": 3, "type": "event"})


def text_append(text, mseq=50):
    return json.dumps({"event": "delta.text_append", "payload": {"message_seq": mseq, "text": text}})


def live_image_script(env, seen, before="Xong rồi, ảnh vịt con đây.", after="Một chú vịt con."):
    def script(sid):
        def history():
            env.s.add(sid, "message.assistant", before)
            presentation(env.s, sid)
            env.s.add(sid, "message.assistant", after)

        def check():
            seen.append(len([d for d in env.tg.docs if d["kind"] == "photo"]))
        return [ts("running"), text_append(before, 50), live_presentation(), check,
                text_append(after, 52), history, ts("completed")]
    return script


def test_live_image_is_sent_during_the_turn_in_order_once(env):
    seen, order = [], []
    orig_send_file, orig_call = env.tg.send_file, env.tg.call

    def send_file(*a, **kw):
        order.append("photo")
        return orig_send_file(*a, **kw)

    def call(method, **p):
        t = p.get("text") or ""
        if method in ("sendMessage", "editMessageText") and "⏳" not in t and " · " not in t:
            order.append((method, t))
        return orig_call(method, **p)
    env.tg.send_file, env.tg.call = send_file, call
    env.s.script = live_image_script(env, seen)
    env.bot.handle_update(msg("duck"))
    assert seen == [1]                       # the photo was out before the turn ended
    before = next(i for i, item in enumerate(order)
                  if item == ("sendMessage", "Xong rồi, ảnh vịt con đây."))
    photo = order.index("photo")
    after = next(i for i, item in enumerate(order)
                 if item == ("sendMessage", "Một chú vịt con."))
    assert photo < before < after
    assert [x for x in order if x == "photo"] == ["photo"]
    final = [x for x in order if x != "photo"][-1]
    assert final[1] == "Một chú vịt con."
    assert env.s.downloads == [DUCK]         # downloaded once, full file
    assert env.tg.docs[0]["data"] == b"FILE:" + DUCK.encode()
    # the monitor and a later look at history do not send it again
    env.bot.check_background(env.bot.chat_state(OWNER)["session_id"])
    assert len(env.tg.docs) == 1 and env.s.downloads == [DUCK]


def test_live_image_first_drops_status_around_media_and_text_follows(env):
    order = []
    orig_send_file, orig_call = env.tg.send_file, env.tg.call

    def send_file(*a, **kw):
        order.append("photo")
        return orig_send_file(*a, **kw)

    def call(method, **p):
        if method == "deleteMessage":
            order.append("delete")
        elif method == "sendMessage" and p.get("text") == "Đây là ảnh.":
            order.append("reply")
        return orig_call(method, **p)
    env.tg.send_file, env.tg.call = send_file, call

    def script(sid):
        def history():
            presentation(env.s, sid)
            env.s.add(sid, "message.assistant", "Đây là ảnh.")
        return [ts("running"), live_presentation(), text_append("Đây là ảnh.", 51), history,
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("duck"))
    assert order == ["delete", "photo", "delete", "reply"]
    assert env.tg.texts()[-1] == "Đây là ảnh."


def test_live_image_threaded_goes_out_before_turn_end(home):
    import time as _t
    server, tg = Server(), FakeTelegram()
    seen = []
    env = types.SimpleNamespace(s=server, tg=tg)

    def script(sid):
        def wait_photo():           # Muse is still working: give the media worker time
            end = _t.time() + 3
            while _t.time() < end and not tg.docs:
                _t.sleep(0.01)
            seen.append(len(tg.docs))
        s = live_image_script(env, [])(sid)
        return s[:3] + [wait_photo] + s[4:]
    server.script = script
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=server.connect))
    bot.edit_interval = 0
    bot.ensure_monitors = lambda restart=False: None
    bot.handle_update(msg("duck"))
    end = _t.time() + 10
    while _t.time() < end and (bot.turns or bot.workers or bot.queues[OWNER]):
        _t.sleep(0.02)
    assert seen == [1]
    assert len(tg.docs) == 1 and server.downloads == [DUCK]
    assert tg.texts()[-1] == "Một chú vịt con."


class SharedGW:
    """A gateway that can be shared (lease/alive), like gateway.Gateway."""
    opened = []

    def __init__(self, server):
        self.inner = FakeGateway(server)
        self.dead = None
        self.closed = False
        self.last_used = 0
        self.pings = 0
        SharedGW.opened.append(self)

    @property
    def alive(self):
        return not self.closed and self.dead is None

    def lease(self):
        from muse_cli.gateway import Lease
        return Lease(self)

    def ping(self):
        self.pings += 1
        if self.dead:
            raise ConnectionError("gone")

    def call_json(self, *a, **kw):
        if self.dead:
            raise ConnectionError("connection lost")
        return self.inner.call_json(*a, **kw)

    def download_file(self, ref, timeout=300):
        if self.dead:
            raise ConnectionError("connection lost")
        return self.inner.download_file(ref)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def close(self):
        self.closed = True


def test_muse_reuses_one_warm_connection(home):
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    for _ in range(5):
        muse.history(None)
    with muse.gw() as g:
        g.call_json("identity")
    muse.download({"path": DUCK})
    assert muse.connects == 1 and len(SharedGW.opened) == 1
    assert not SharedGW.opened[0].closed          # a lease's close() keeps it up


def test_muse_reconnects_after_a_drop(home):
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    first = muse.history(None)
    SharedGW.opened[0].dead = ConnectionError("reset by peer")
    assert muse.history(None) == first            # transparently on a new connection
    assert muse.connects == 2 and SharedGW.opened[0].closed and SharedGW.opened[1].alive


def test_muse_retries_once_when_the_connection_dies_mid_call(home):
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    muse.warm()
    g = SharedGW.opened[0]
    orig = g.call_json
    calls = []

    def flaky(*a, **kw):          # alive until the call fails, as when the reader sees the drop
        calls.append(1)
        g.dead = ConnectionError("eof")
        raise ConnectionError("eof")
    g.call_json = flaky
    assert muse.call("identity") == {"name": "Muse"}
    assert calls == [1] and muse.connects == 2
    g.call_json = orig


def test_heartbeat_pings_idle_connection_and_reconnects(home):
    import time as _t
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    muse.warm()
    muse.start_heartbeat(interval=0.05)
    end = _t.time() + 3
    while _t.time() < end and not SharedGW.opened[0].pings:
        _t.sleep(0.01)
    assert SharedGW.opened[0].pings >= 1
    SharedGW.opened[0].dead = ConnectionError("gone")
    end = _t.time() + 8
    while _t.time() < end and len(SharedGW.opened) < 2:
        _t.sleep(0.02)
    muse.stop_heartbeat()
    assert len(SharedGW.opened) == 2 and SharedGW.opened[1].alive


def test_profile_reload_without_change_keeps_connection(home):
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    muse.reload()
    muse.warm()
    muse.reload()                                 # e.g. /autoapprove: same cookies and VM
    assert SharedGW.opened[0].alive
    muse.reset()                                  # /login, /profile
    assert SharedGW.opened[0].closed


def test_telegram_calls_run_on_warm_pool_threads(monkeypatch):
    import threading as _th
    from muse_cli.telegram.tgapi import TelegramAPI
    api = TelegramAPI(TOKEN)
    names = []

    def post_now(method, timeout, **kw):
        names.append((method, _th.current_thread().name))
        return {"ok": True}
    monkeypatch.setattr(api, "_post_now", post_now)
    ts_ = [_th.Thread(target=api._post, args=("sendMessage", 5)) for _ in range(3)]
    for t in ts_:
        t.start()
    for t in ts_:
        t.join()
    api._post("getUpdates", 5)
    assert all(n.startswith("tg-http") for m, n in names if m == "sendMessage")
    assert [n for m, n in names if m == "getUpdates"] == [_th.current_thread().name]


def test_live_image_last_removes_the_empty_trailing_bubble(env):
    def script(sid):
        def history():
            env.s.add(sid, "message.assistant", "Đây là ảnh.")
            presentation(env.s, sid)
        return [ts("running"), text_append("Đây là ảnh.", 50), live_presentation(), history,
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("duck"))
    assert len(env.tg.docs) == 1
    assert [p["message_id"] for p in env.tg.sent("deleteMessage")] == [1, 3]
    finals = [p["text"] for p in env.tg.sent("sendMessage")
              if not (p.get("text") or "").startswith(("⏳", "⌛"))]
    assert finals == ["Đây là ảnh."]
    assert not any("Đây là ảnh." in p.get("text", "")
                   for p in env.tg.sent("editMessageText"))


def test_curl_sessions_are_never_shared_between_threads(monkeypatch):
    """0.5.6 regression: one curl_cffi Session shared by the poller and other
    threads hung Telegram calls; each thread must get its own session, and a
    created session must not bypass the warm pool."""
    import threading as _th
    import types
    from muse_cli.telegram.tgapi import TelegramAPI
    made = []

    class FakeSession:
        def __init__(self):
            made.append(_th.current_thread().name)

        def post(self, url, timeout=None, **kw):
            return types.SimpleNamespace(json=lambda: {"ok": True, "result": True}, status_code=200)

    import curl_cffi.requests as rq
    monkeypatch.setattr(rq, "Session", FakeSession)
    api = TelegramAPI(TOKEN)
    api.call("getUpdates")                       # main thread: its own session
    seen = []
    orig = api._post_now

    def spy(method, timeout, **kw):
        seen.append(_th.current_thread().name)
        return orig(method, timeout, **kw)
    monkeypatch.setattr(api, "_post_now", spy)
    t = _th.Thread(target=api.call, args=("sendMessage",), kwargs={"chat_id": 1, "text": "x"})
    t.start()
    t.join()
    assert seen and seen[0].startswith("tg-http")            # still routed to the pool
    assert len(made) == 2 and made[0] != made[1]             # distinct per-thread sessions


# -- a dropped gateway connection is invisible unless it stays down (0.5.8) ----------------------
def _drop_current(msg="gateway connection lost: gateway connection closed"):
    SharedGW.opened[-1].dead = ConnectionError(msg)
    raise ConnectionError(msg)


@pytest.fixture
def shared_env(home):
    server = Server()
    SharedGW.opened = []
    tg = FakeTelegram()
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=lambda cfg: SharedGW(server)), sync=True)
    bot.edit_interval = 0
    return types.SimpleNamespace(bot=bot, tg=tg, s=server, home=home)


def _no_warning(tg):
    bad = [t for t in tg.texts() if t and ("⚠️" in t or "connection" in t.lower())]
    assert bad == []


def test_drop_mid_turn_resumes_without_duplicate_replies(shared_env):
    env = shared_env
    other = "sandbox://workspace/imagine_media/second.webp"
    calls, order = [], []
    orig_send_file, orig_call = env.tg.send_file, env.tg.call

    def send_file(chat_id, name, data, **kw):
        order.append(("file", name))
        return orig_send_file(chat_id, name, data, **kw)

    def call(method, **p):
        t = p.get("text") or ""
        if method == "sendMessage" and "⏳" not in t and " · " not in t:
            order.append((method, t))
        if method == "deleteMessage":
            order.append(("delete", p["message_id"]))
        return orig_call(method, **p)
    env.tg.send_file, env.tg.call = send_file, call

    def script(sid):
        calls.append(sid)
        if len(calls) == 1:             # live: text, an image, then the connection drops
            def gap():
                env.s.add(sid, "message.assistant", "Xong rồi, ảnh vịt con đây.")
                presentation(env.s, sid)
                # said while the connection was down: another image and more text
                presentation(env.s, sid, path=other, label="Second")
                _drop_current()
            return [ts("running"), text_append("Xong rồi, ảnh vịt con đây.", 50), live_presentation(), gap]

        def tail():
            env.s.add(sid, "message.assistant", "Một chú vịt con.")
        # resubscribed on the new connection: the server replays the state, the turn ends
        return [ts("running"), tail, ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("duck"))
    assert len(calls) == 2 and len(SharedGW.opened) == 2      # reconnected once, resubscribed
    _no_warning(env.tg)
    # Muse's order, nothing lost, nothing twice. The first image was sent live
    # before its text reply was finalized; the recovered image stays between replies.
    before = order.index(("sendMessage", "Xong rồi, ảnh vịt con đây."))
    first_file = order.index(("file", "media-generation-duck-0-abc.webp"))
    second_file = order.index(("file", "second.webp"))
    after = next(i for i, item in enumerate(order)
                 if item == ("sendMessage", "Một chú vịt con."))
    deletes = [i for i, item in enumerate(order)
               if isinstance(item, tuple) and item[0] == "delete"]
    assert deletes[0] < first_file < before < second_file < after
    assert len(deletes) == 2 and deletes[1] < before
    assert sorted(env.s.downloads) == sorted([DUCK, other])
    assert not env.bot.turns


def test_drop_in_a_text_turn_delivers_one_permanent_reply(shared_env):
    env = shared_env
    calls = []

    def script(sid):
        calls.append(1)
        if len(calls) == 1:
            return [ts("running"), text_append("Hel", 60), lambda: _drop_current()]
        return [ts("running"), lambda: env.s.add(sid, "message.assistant", "Hello there."),
                ts("completed")]
    env.s.script = script
    env.bot.handle_update(msg("hi"))
    _no_warning(env.tg)
    first_bubble = env.tg.sent("sendMessage")[0]
    assert "正在发送给 Muse" in first_bubble["text"]
    assert len(env.tg.sent("sendMessage")) == 2  # initial status and final reply
    assert _last_body_text(env.tg) == "Hello there."
    assert not env.bot.statuses
    assert not any("Hello there." in (p.get("text") or "")
                   for p in env.tg.sent("editMessageText"))


def test_monitor_resubscribes_and_catches_up_once(home):
    import time as _t
    server, tg = Server(), FakeTelegram()
    SharedGW.opened = []
    bot = tgbot.Bot(tg, muse=tgbot.Muse(connector=lambda cfg: SharedGW(server)), sync=True)
    bot.check_background(None)                                # watermark: now
    subs = []

    def script(sid):
        subs.append(1)
        if len(subs) == 1:
            def gap():                  # Muse answers in the background while we are down
                for i in range(20):     # lots of history: more than the usual 15-event look
                    server.add(None, "tool.call", f"step {i}")
                server.add(None, "message.assistant", "Background answer")
                presentation(server, None, path="sandbox://workspace/bg.webp", label="BG")
                for i in range(20):
                    server.add(None, "tool.call", f"after {i}")
                _drop_current()
            return [gap]
        return ["IDLE"]
    server.script = script
    server.idle_cap = 5
    m = tgbot.Monitor(bot, None)
    m.dirty_at = None
    m.start()
    end = _t.time() + 5
    while _t.time() < end and not (tg.docs and any("Background answer" in (t or "") for t in tg.texts())):
        _t.sleep(0.02)
    m.stop()
    m.join(timeout=6)
    assert len(subs) >= 2 and len(SharedGW.opened) == 2
    assert [t for t in tg.texts() if t and "Background answer" in t] != []
    assert len([t for t in tg.texts() if t and "Background answer" in t]) == 1
    assert [d["name"] for d in tg.docs] == ["bg.webp"]
    _no_warning(tg)
    bot.check_background(None, 60)                           # a later look sends nothing again
    assert len([t for t in tg.texts() if t and "Background answer" in t]) == 1 and len(tg.docs) == 1


def test_command_during_a_drop_is_retried_silently(shared_env):
    env = shared_env
    env.bot.muse.warm()
    SharedGW.opened[0].dead = ConnectionError("gateway connection lost: gateway connection closed")
    env.bot.handle_update(msg("/history"))
    _no_warning(env.tg)
    assert "hello earlier" in " ".join(t for t in env.tg.texts() if t)
    assert len(SharedGW.opened) == 2


def test_lost_write_is_not_repeated_but_unsent_one_is(home):
    from muse_cli.gateway import ConnectionDown
    server = Server()
    SharedGW.opened = []
    muse = tgbot.Muse(connector=lambda cfg: SharedGW(server))
    muse.warm()
    g = SharedGW.opened[0]
    sent = []

    def lost(method, *a, **kw):      # the request went out, then the connection died
        sent.append(method)
        g.dead = ConnectionError("eof")
        raise ConnectionError("gateway connection lost: eof")
    g.call_json = lost
    with pytest.raises(ConnectionError):
        muse.call("session.start", body={"params": {}})
    assert sent == ["session.start"]                          # not sent twice
    g2 = SharedGW.opened[-1]
    if not g2.alive or g2 is g:
        muse.live()
        g2 = SharedGW.opened[-1]

    def down(method, *a, **kw):      # dead before sending: safe to repeat
        g2.dead = ConnectionDown("down")
        raise ConnectionDown("gateway connection is down")
    g2.call_json = down
    assert muse.call("session.start", body={"params": {"title": "x"}}) == {"session_id": "T1"}


def test_prolonged_outage_notifies_once_then_reconnected_once(home):
    server, tg = Server(), FakeTelegram()
    state = {"up": False}

    def connector(cfg):
        if not state["up"]:
            raise ConnectionError("network unreachable")
        return SharedGW(server)
    SharedGW.opened = []
    muse = tgbot.Muse(connector=connector)
    muse.DOWN_NOTICE, muse.DOWN_FAILS, muse.FAIL_SPACING = 0.2, 99, 0
    bot = tgbot.Bot(tg, muse=muse, sync=True)
    import time as _t
    for _ in range(3):                  # a short blip: no notice
        with pytest.raises(ConnectionError):
            muse.live()
    assert not tg.texts()
    _t.sleep(0.25)
    for _ in range(10):                 # still down past DOWN_NOTICE: one notice, not ten
        with pytest.raises(ConnectionError):
            muse.live()
    downs = [t for t in tg.texts() if "暂时无法连接 Muse" in t]
    assert len(downs) == 1
    state["up"] = True
    muse.live()
    muse.live()
    ups = [t for t in tg.texts() if "已重新连接 Muse" in t]
    assert len(ups) == 1 and len(tg.texts()) == 2
    # a later blip that recovers at once stays silent
    SharedGW.opened[-1].dead = ConnectionError("blip")
    muse.live()
    assert len(tg.texts()) == 2


def test_failed_reconnects_in_a_row_also_notify_once(home):
    tg = FakeTelegram()

    def connector(cfg):
        raise ConnectionError("no route")
    muse = tgbot.Muse(connector=connector)
    muse.DOWN_FAILS, muse.FAIL_SPACING = 3, 0
    tgbot.Bot(tg, muse=muse, sync=True)
    for _ in range(6):
        with pytest.raises(ConnectionError):
            muse.live()
    assert len([t for t in tg.texts() if "暂时无法连接 Muse" in t]) == 1


# -- review fixes for the allow_once fallback (0.6.0) -----------------------------------------
def test_background_undecidable_approval_gets_allow_once_buttons(env):
    env.bot.on_pending([NO_FOREVER])                 # auto-approve on, fallback off
    assert env.s.decided == []
    assert sum("🔐" in (t or "") for t in env.tg.texts()) == 1   # not left unseen
    assert "✅ 仅这一次" in env.tg.buttons() and "✅ 总是允许" not in env.tg.buttons()
    env.bot.on_pending([NO_FOREVER])                 # announced once
    assert sum("🔐" in (t or "") for t in env.tg.texts()) == 1
    press(env, "✅ 仅这一次")
    assert env.s.decided == [("a9", "allow_once")]
    assert "已仅允许这一次" in env.tg.texts()[-1]


def test_turn_needs_approval_buttons_match_offered_options(env):
    env.s.approvals = [NO_FOREVER]
    env.s.script = lambda sid: [ts("running"), snapshot(NO_FOREVER)]
    env.bot.handle_update(msg("clone the repo"))      # fallback off: the turn stops for a human
    assert "🔐 待审批" in _last_body_text(env.tg)
    assert "✅ 仅这一次" in env.tg.buttons() and "✅ 总是允许" not in env.tg.buttons()


def test_turn_note_names_kind_and_scope(env):
    env.bot.state["auto_allow_once"] = True
    env.s.approvals = [NO_FOREVER]
    env.s.script = lambda sid: [ts("running"), snapshot(NO_FOREVER),
                                lambda: env.s.add(sid, "message.assistant", "cloned"), ts("completed")]
    env.bot.handle_update(msg("clone the repo"))
    final = _last_body_text(env.tg)
    assert "已自动审批（仅这一次）：Share info with github.com [network_access github.com]" in final
