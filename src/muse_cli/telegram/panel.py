"""Native Telegram management panel. Page links survive a bot restart."""

import shlex

from .tgapi import button, esc, keyboard


HELP = """<b>Telegram 上的 Muse</b>
直接发消息即可在当前会话和 Muse 聊天。发送照片或文件会保存到 Muse 的系统文件目录 <code>telegram-inbox/</code>，并通知 Muse。

<b>会话</b>
/chats 切换侧边会话 · /main 查看主对话 · /new [标题]（仅侧边话题）重置会话 · /topics 查看话题映射 · /topic clear [ID] 解除映射
/history [条数] 历史消息 · /unread 未读消息数 · /stop 停止当前任务
/rename &lt;标题&gt; 重命名 · /pin 置顶 · /unpin 取消置顶 · /archive 归档 · /unarchive 取消归档 · /delete 删除

<b>Muse</b>
/status 查看状态 · /approvals 处理待审批请求
/autoapprove on|off|status 管理自动审批
/autoapprove once on|off|status 管理仅本次允许的备用选项
/watch on|off 开关实时进度转发
/topics on|off|status 开关私聊话题（默认关）
/files 最近文件 · /feed 动态 · /goals 目标列表 · /goal &lt;ID&gt; 目标详情 · /ideas 点子 · /usage 套餐用量 · /wake 唤醒虚拟机

<b>系统文件</b>
/fs ls [路径] · /fs tree [路径] [深度] · /fs cat &lt;路径&gt; · /fs get &lt;路径&gt;
/fs find &lt;名称&gt; · /fs stat &lt;路径&gt; · /fs mkdir &lt;路径&gt; · /fs mv &lt;源路径&gt; &lt;目标路径&gt; · /fs rm [-r] &lt;路径&gt;

<b>管理</b>
/profile 切换配置 · /login 更新登录 Cookie · /cancel 取消登录 · /update 更新并重启 · /raw &lt;方法&gt; [JSON] 直接调用网关"""


PAGES = {"home", "chats", "settings", "tools", "help", "close", "files", "thread", "upgrade"}


def link(label, page):
    return button(label, "p:" + page)


def action(bot, label, command, arg="", back="home", target=None):
    return button(label, bot.cb("panel_command", command, arg, back, target))


def paginate(bot, items, arg, command, back):
    size = 8
    page = min(int(arg) if arg.isdecimal() else 0, (len(items) - 1) // size)
    start = page * size
    nav = []
    if page:
        nav.append(action(bot, "◀ 上一页", command, str(page - 1), back))
    if start + size < len(items):
        nav.append(action(bot, "下一页 ▶", command, str(page + 1), back))
    return items[start:start + size], nav


# Operations that require a value use a reply to one specific prompt.
FIELDS = {
    "rename": ("新标题", "rename", ""), "raw": ("方法名及可选的 JSON 请求体", "raw", ""),
    "ls": ("目录路径", "fs", "ls"), "tree": ("目录路径", "fs", "tree"),
    "cat": ("文件路径", "fs", "cat"), "get": ("文件路径", "fs", "get"),
    "find": ("要查找的名称", "fs", "find"), "stat": ("文件或目录路径", "fs", "stat"),
    "mkdir": ("新目录路径", "fs", "mkdir"), "mv": ("源路径和目标路径，各占一行", "fs", "mv"),
    "rm": ("要删除的文件或空目录路径", "fs", "rm"),
}
PROMPT_TITLE = "Muse 面板输入"


def field(bot, label, key, target=None):
    return button(label, bot.cb("panel_prompt", key, target))


def prompt(bot, chat_id, uid, key, target):
    if key == "raw" and uid != bot.owner:
        return
    profile, sid = bot.profile, bot.chat_state(chat_id)["session_id"]
    route_key = bot.route_key(chat_id, bot.current_thread_id(chat_id))
    if target and target != (profile, sid):
        return bot.send(chat_id, "当前聊天已切换，请在面板中重新选择聊天。")
    text = f"{PROMPT_TITLE} · {FIELDS[key][0]}\n请回复这条提示填写。"
    markup = {"force_reply": True} if chat_id == uid else None
    prompt_id = bot.send(chat_id, text, markup, html=False)
    with bot.lock:
        bot.panel_prompts[route_key, uid] = (prompt_id, profile, sid, key, bot.clock() + 300)


def take_reply(bot, chat_id, uid, msg):
    parent = msg.get("reply_to_message") or {}
    if not (parent.get("text") or "").startswith(PROMPT_TITLE + " · "):
        return False
    with bot.lock:
        route_key = bot.route_key(chat_id, bot.current_thread_id(chat_id))
        request = bot.panel_prompts.get((route_key, uid))
        if request and request[0] == parent.get("message_id"):
            del bot.panel_prompts[route_key, uid]
        else:
            request = None
    if not request:
        # A bot prompt can outlive the process or be answered by a different user.
        sender = parent.get("from") or {}
        username = bot.conf.get("bot_username")
        if not username or not sender.get("is_bot") or sender.get("username") != username:
            return False
        bot.send(chat_id, "这条填写提示已失效，请重新选择面板操作。")
        return True
    _, profile, sid, key, deadline = request
    if bot.clock() >= deadline or profile != bot.profile or sid != bot.chat_state(chat_id)["session_id"]:
        bot.send(chat_id, "填写已超时或聊天已切换，请重新选择面板操作。")
        return True
    value = (msg.get("text") or "").strip()
    name, prefix = FIELDS[key][1:]
    if not value:
        bot.send(chat_id, "需要填写文字，请重新选择面板操作。")
        return True
    if name == "fs":
        paths = value.splitlines() if key == "mv" else [value]
        if key == "mv" and len(paths) != 2:
            bot.send(chat_id, "移动文件需要两行路径，请重新选择「移动」。")
            return True
        value = shlex.join([prefix, *paths])
    bot.background(bot.run_command, chat_id, uid, name, value, msg)
    return True


def card(bot, chat_id, mid, text, rows, back=None, html=True):
    if back:
        nav = [link("🏠 主面板", "home")]
        if back != "home":
            nav.insert(0, link("◀ 返回", back))
        rows = [*rows, nav]
    markup = keyboard(rows)
    if mid is None:
        return bot.send(chat_id, text, markup, html=html)
    return bot.edit(chat_id, mid, text, markup, html=html)


def show(bot, chat_id, mid, page, uid):
    if page == "close":
        with bot.lock:
            route_key = bot.route_key(chat_id, bot.current_thread_id(chat_id))
            bot.panel_prompts.pop((route_key, uid), None)
        return bot.edit(chat_id, mid, "管理面板已收起。", keyboard([]), html=False)
    if page == "chats":
        return bot.show_chats(chat_id, mid, 0, from_panel=True)
    if page == "help":
        return card(bot, chat_id, mid, HELP, [], "tools")
    if page == "files":
        rows = [
            [action(bot, "📂 根目录", "fs", "ls", page), field(bot, "打开目录", "ls")],
            [field(bot, "查看文件", "cat"), field(bot, "下载文件", "get")],
            [field(bot, "查找", "find"), field(bot, "属性", "stat")],
            [field(bot, "目录树", "tree"), field(bot, "新建目录", "mkdir")],
            [field(bot, "移动", "mv"), field(bot, "删除", "rm")],
        ]
        return card(bot, chat_id, mid, "<b>系统文件</b>", rows, "tools")
    if page == "thread":
        chat = bot.chat_state(chat_id)
        thread_id = bot.current_thread_id(chat_id)
        if thread_id is None:
            title = "主对话（General） · session_id=None"
            rows = [[action(bot, "未读消息", "unread", back=page)],
                    [action(bot, "查看侧边话题", "topic", back=page)]]
        else:
            title = f"侧边话题 · {chat.get('title') or thread_id} · ID {thread_id}"
            rows = [[action(bot, "未读消息", "unread", back=page),
                     action(bot, "解除话题映射", "topic", "clear", page)]]
        if chat["session_id"]:
            target = (bot.profile, chat["session_id"])
            def manage(label, name):
                return action(bot, label, name, back=page, target=target)

            rows.extend([
                [field(bot, "✏️ 重命名", "rename", target), manage("🗑 删除聊天", "delete")],
                [manage("置顶", "pin"), manage("取消置顶", "unpin")],
                [manage("归档", "archive"), manage("取消归档", "unarchive")],
            ])
        return card(bot, chat_id, mid, "<b>当前聊天</b> · " + esc(title), rows, "chats")
    if page == "upgrade":
        if uid != bot.owner or chat_id != uid:
            return
        return card(bot, chat_id, mid, "更新完成后，机器人会重新启动。现在更新吗？",
                    [[action(bot, "确认更新并重启", "update", back="settings")]], "settings")
    if page == "tools":
        rows = [
            [action(bot, "📰 动态", "feed", back=page), action(bot, "🎯 目标", "goals", back=page)],
            [action(bot, "💡 点子", "ideas", back=page), action(bot, "📊 套餐用量", "usage", back=page)],
            [link("📂 系统文件", "files"), action(bot, "⏰ 唤醒虚拟机", "wake", back=page)],
            [link("📖 命令速查", "help")],
        ]
        return card(bot, chat_id, mid, "<b>Muse 工具</b>", rows, "home")
    if page == "settings":
        def switch(label, name, on, prefix=""):
            return action(bot, f"{label} · {'开' if on else '关'}", name,
                          prefix + ("off" if on else "on"), page)

        rows = [[switch("👀 进度转发", "watch", bot.state.get("watch"))]]
        if uid == bot.owner:
            rows[0].append(switch("🔐 自动审批", "autoapprove", bot.auto_approve))
            rows.append([switch("仅这一次备用审批", "autoapprove", bot.auto_allow_once, "once "),
                         switch("🧵 私聊话题", "topics", bot.state.get("private_topics") is True)])
        if uid == bot.owner and chat_id == uid:
            rows.append([action(bot, "👤 切换配置", "profile", back=page),
                         action(bot, "🔑 更新登录", "login", back=page)])
            rows.append([field(bot, "调用网关方法", "raw"), link("更新机器人", "upgrade")])
        text = ("<b>机器人设置</b>\n\n当前配置：" + esc(bot.profile)
                + "\n点击开关即可更改。开启自动审批后，机器人会优先选择「总是允许」。")
        return card(bot, chat_id, mid, text, rows, "home")

    chat = bot.chat_state(chat_id)
    turn = bot.active_turn(chat_id)
    route_title = (f"侧边话题 · {chat.get('title') or chat.get('thread_id')} · ID "
                   f"{chat.get('thread_id')}" if chat.get("thread_id") is not None
                   else "主对话（General）")
    text = ("<b>Muse 管理面板</b>\n\n"
            f"💬 当前聊天：{esc(route_title[:160])}\n"
            f"⏱ 本聊天任务：{esc(turn.status) if turn else '空闲'}\n"
            f"🔐 自动审批：{'已开启' if bot.auto_approve else '已关闭'}\n\n"
            "直接发消息与 Muse 聊天。")
    rows = [[link("💬 聊天管理", "chats")]]
    if uid == bot.owner:
        rows[0].append(action(bot, "🔐 待审批", "approvals"))
    rows.extend([
        [action(bot, "📁 最近文件", "files"), action(bot, "📡 运行状态", "status")],
        [link("🧰 Muse 工具", "tools"), link("⚙️ 设置", "settings")],
    ])
    if turn:
        rows.append([button("⏹ 停止当前任务", bot.cb("panel_stop", turn.started))])
    rows.append([link("收起面板", "close")])
    return card(bot, chat_id, mid, text, rows)


def run(bot, chat_id, mid, uid, name, arg, back):
    """Reuse normal command handlers and their sender authorization."""
    def reply(dest, text, markup=None, html=True, **_):
        if name in ("watch", "autoapprove", "topics"):
            return show(bot, dest, mid, "settings", uid)
        rows = (markup or {}).get("inline_keyboard", [])
        if name == "login" and uid == chat_id == bot.owner:
            rows = [[action(bot, "取消登录", "cancel", back="settings")]]
        return card(bot, dest, mid, text, rows, back, html)

    return bot.run_command(chat_id, uid, name, arg, None, reply=reply)
