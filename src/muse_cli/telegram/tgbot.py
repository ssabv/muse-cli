"""`muse-cli telegram`: operate your Muse from a Telegram bot.

One long-polling process (getUpdates, no webhook, no extra dependency) that
bridges a Telegram bot to the active muse-cli profile:

- plain messages go to Muse in the chat's current conversation and each reply
  is sent as a permanent Telegram message beneath one changing status message;
- questions/widgets become inline buttons; approvals are auto-approved with
  Muse's forever choice (allow_always) unless /autoapprove off;
- photos/documents are uploaded to System Files (telegram-inbox/);
- slash commands cover chats, history, approvals, files, fs, feed, goals,
  ideas, usage, profiles, wake, update, stop and raw;
- a background monitor forwards Muse messages that arrive outside a turn the
  bot started, new approvals, and a one-time "cookies expired" notice.

Only Telegram user ids in the allowlist get any answer; everything else is
dropped silently. The bot token lives in telegram.json (mode 600) in the
profile folder and is never logged.
"""
import collections
import getpass
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from .. import __version__
from . import backend, panel
from ..conn import Muse as _SharedMuse, SharedConn, _safe_to_repeat  # noqa: F401 (re-exported)
from ..gateway import AuthError, GatewayError, load_cookies
from .tgapi import (CHUNK, UPLOAD_LIMIT, TelegramAPI, TelegramError, button, doc_name, esc,
                    classify_error, file_kind, keyboard, md_to_html, needs_document, split_text)
from ..wait import (FOREVER, choose_auto_decision, describe_approval, event_name,
                   in_scope, offers_forever, pending_approvals, replies_after)

log = logging.getLogger("muse_cli.telegram")

CONFIG_NAME = "telegram.json"
STATE_NAME = "telegram-state.json"
LOCK_NAME = "telegram.lock"
INBOX = "telegram-inbox"
EDIT_INTERVAL = 1.0          # seconds between edits of a streaming reply
PREVIEW_MIN_INTERVAL = 0.25  # Telegram edits are never sent more frequently than this
PREVIEW_TICK_INTERVAL = 2.0  # elapsed preview status refresh cadence
MAX_PREVIEW_FAILURES = 3
SENT_LEDGER_RETENTION = 7 * 24 * 60 * 60
TURN_TIMEOUT = 6 * 3600      # how long one turn is followed before handing off
POLL_FALLBACK = 3.0          # history poll when no live deltas arrive (side chats)
WATCH_FLUSH = 3.0            # /watch batches events at most this often
TYPING_REFRESH = 4.5         # Telegram typing actions expire after about five seconds
CHATS_PAGE = 8
MAX_FILES_PER_TURN = 6
MAIN = "main"                # state key for the main chat (session_id None)
MAIN_TITLE_PLACEHOLDERS = frozenset(("主聊天", "Main", "主对话", "主对话（General）", "General"))
WATCHDOG = 20                # a turn with no live record this long is re-checked on the server
MONITOR_WATCHDOG = 60         # a monitor with no scoped progress this long resubscribes + checks history
MONITOR_IDLE = 60             # monitor subscribe: no record this long ends the stream
MONITOR_OVERALL = 300         # monitor subscribe: hard cap, then resubscribe
MONITOR_RECHECK = 30          # idle history recheck: catches status flips after turn end
BACKGROUND_SWEEP = 45         # independent timer: catches replies between turns
BACKGROUND_SWEEP_LIMIT = 120  # history depth for the independent sweep
STATUS_GRACE = 30             # text unchanged this long without completed status still delivers
PENDING_TOPIC_TTL = 3600      # keep unbound Telegram topic metadata only briefly in memory
PENDING_TOPIC_LIMIT = 256
MEDIA_FETCH_WAIT = 120        # bound on waiting for one prefetched media download
CLAIM_CHAIN_MAX = 3           # claim takeovers followed before taking over anyway
QUEUE_RECHECK = 8            # a new message waits this long for a re-checked turn to end

COMMANDS = [("menu", "打开 Muse 管理面板")]
_CURRENT_ROUTE = object()


def private_topics_enabled(state=None) -> bool:
    """Private topics removed: Telegram creates a new topic per message
    from All Messages, splitting the main conversation. Always off;
    startup actively disables topic mode on the bot."""
    return False


def resolve_private_topic_thread_id(message: dict, state=None) -> int | None:
    """Return an explicitly identified non-General private topic, else Main."""
    if not private_topics_enabled(state):
        return None
    if not isinstance(message, dict) or message.get("is_topic_message") is not True:
        return None
    chat = message.get("chat")
    if isinstance(chat, dict) and chat.get("type") != "private":
        return None
    thread_id = message.get("message_thread_id")
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 1:
        return None
    return thread_id


def _topic_thread_id(message: dict) -> int | None:
    """A service update names its topic even when ordinary-message flags are absent."""
    thread_id = message.get("message_thread_id") if isinstance(message, dict) else None
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 1:
        topic = (message or {}).get("forum_topic_created") or {}
        thread_id = topic.get("message_thread_id")
    if isinstance(thread_id, int) and not isinstance(thread_id, bool) and thread_id > 1:
        return thread_id
    return None


def _thread_params(thread_id):
    return {"message_thread_id": thread_id} if thread_id is not None else {}


def _valid_side_thread_id(thread_id: object) -> bool:
    return (isinstance(thread_id, int) and not isinstance(thread_id, bool) and thread_id > 1)


def _saved_side_title(value, thread_id):
    title = str(value or "").strip()
    if not title or title in MAIN_TITLE_PLACEHOLDERS or title == f"话题 {thread_id}":
        return ""
    return title


# -- files ------------------------------------------------------------------------
def write_private_json(path, data):
    """Atomically write JSON readable only by the owner (mode 600)."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def read_json(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def config_path(home=None):
    return os.path.join(home or backend.config_dir(), CONFIG_NAME)


def state_path(home=None):
    return os.path.join(home or backend.config_dir(), STATE_NAME)


# -- Muse access ------------------------------------------------------------------
class Muse(_SharedMuse):
    """The bot's Muse connection (see conn.Muse); logs to the bot's log."""

    def __init__(self, *a, **kw):
        kw.setdefault("log", log)
        super().__init__(*a, **kw)


# -- small helpers -----------------------------------------------------------------
def _payload(ev):
    p = ev.get("payload")
    return p if isinstance(p, dict) else {}


def ev_text(ev):
    from ..wait import clean_text
    p = _payload(ev)
    text = p.get("display_text") or p.get("content") or ev.get("display_text") or ""
    # Muse embeds [[hatch_widget:...]] in the text; the options travel in the
    # payload and become buttons, so the marker must never reach the chat.
    return clean_text(text)


def fmt_secs(s):
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def looks_like_login(text):
    """Recognize cookie headers, JSON exports and Netscape rows, not conversational mentions."""
    return bool(re.search(r'(?:^|;)[ \t]*hatch_sess=|^[^\n]*\thatch_sess\t|"hatch_sess"\s*:', text, re.M))


def option_label(o):
    if isinstance(o, dict):
        return str(o.get("label") or o.get("text") or o.get("title") or o.get("value") or "")
    return str(o)


def option_value(o):
    if isinstance(o, dict):
        return str(o.get("value") or o.get("label") or o.get("text") or o.get("title") or "")
    return str(o)


_OPT_RE = re.compile(r"^\s*(?:\(?\d{1,2}[.)]|\(?[A-Ha-h][.)]|[-•*])\s+(.{1,80}?)\s*$")
GENERIC_ANSWERS = [("👍 是", "是"), ("👎 否", "否"), ("▶️ 继续", "继续")]


def _delivery_replies(replies):
    from ..wait import clean_text
    result = []
    for reply in replies or []:
        text = clean_text(str(reply.get("text") or ""))
        if text:
            result.append({**reply, "text": text})
    return result


def question_options(res):
    """Buttons for a turn that ended asking something: widget options first,
    then a short numbered/bulleted list at the end of the reply, else generic."""
    for w in res.get("widgets") or []:
        opts = [o for o in (w.get("options") or []) if option_label(o)]
        if opts:
            return [(option_label(o), option_value(o)) for o in opts[:10]]
    replies = _delivery_replies(res.get("replies"))
    text = replies[-1]["text"] if replies else ""
    tail = [ln for ln in text.splitlines() if ln.strip()][-12:]
    found = []
    for ln in tail:
        m = _OPT_RE.match(ln)
        if m:
            found.append(re.sub(r"[*_`]", "", m.group(1)).strip())
        elif found and not ln.strip().endswith(("?", "？")):
            found = []  # options must be the last block (before a closing question)
    if 2 <= len(found) <= 8:
        return [(f, f) for f in found]
    return list(GENERIC_ANSWERS)


def _tool_name(p):
    return p.get("tool_name") or p.get("name") or p.get("display_name") or p.get("title")


def watch_line(ev):
    """One short line for /watch, or None for noise (text deltas etc.)."""
    name = event_name(ev) or ""
    p = _payload(ev)
    if name == "delta.tool_start":
        detail = p.get("display_text") or p.get("summary") or p.get("activity_text") or ""
        return f"🔧 {_tool_name(p) or '工具'}" + (f": {str(detail)[:120]}" if detail else "")
    if name == "agent.status":
        if p.get("activity_code") == "online":
            return "⏳ Muse 正在收尾…"     # idle; the turn end is being confirmed
        t = p.get("activity_text") or p.get("status_text") or p.get("text")
        return f"⏳ {_activity(t)[:160]}" if t else None
    if name == "task.status":
        if p.get("root_agent_id") and p.get("agent_id") and p["agent_id"] != p["root_agent_id"]:
            return f"   ↳ 子代理：{status_label(p.get('status'))}"
        return f"📋 任务：{status_label(p.get('status'))}" if p.get("status") else None
    if name == "delta.message_done":
        return "💬 消息已完成"
    if name.startswith("approvals") and (p.get("pending_approvals") or p.get("pending")):
        return "🔐 等待审批"
    return None


_STATUS_LABELS = {
    "running": "运行中", "pending": "等待中", "queued": "已排队", "completed": "已完成",
    "failed": "失败", "interrupted": "已中断", "cancelled": "已取消", "canceled": "已取消",
    "idle": "空闲", "paused": "已暂停", "active": "进行中", "done": "已完成",
}


def status_label(value):
    return _STATUS_LABELS.get(value, value or "未知")


def _activity(t):
    """Muse says "is working" / "is responding" about itself: name the subject."""
    t = str(t).strip()
    known = {"is working": "Muse 正在处理", "is responding": "Muse 正在回复",
             "Updating plan": "正在更新计划", "Creating image": "正在生成图片"}
    return known.get(t, "Muse " + t if t.startswith(("is ", "was ")) else t)


def status_from_event(ev):
    name = event_name(ev) or ""
    p = _payload(ev)
    if name == "delta.tool_start":
        tool = _tool_name(p)
        return f"🔧 {tool}" if tool else "🔧 正在使用工具"
    if name == "agent.status":
        return app_status(p)
    return None


def app_status(p):
    """The live status line the Muse app shows under the agent's name, from an
    agent.status payload: activity_emoji + activity_text (e.g. "🦆 Planning
    ducks"); generic ones ("is working") get ⏳ and a subject."""
    if p.get("activity_code") == "online":
        return "⏳ Muse 正在收尾…"     # idle; the turn end is being confirmed
    t = str(p.get("activity_text") or p.get("status_text") or "").strip()
    if not t:
        return None
    emoji = str(p.get("activity_emoji") or "").strip()[:8]
    return f"{emoji or '⏳'} {_activity(t)[:120]}"


def short(text, n=24):
    """A short prefix of a message for logs (never the whole content)."""
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:n] + "…"


def _strip_tags(text):
    import html as _h
    return _h.unescape(re.sub(r"<[^>]+>", "", text))


def _skippable_chunk_error(error):
    category = classify_error(error)
    if category in ("rate_limit", "retryable"):
        return False
    code = getattr(error, "code", None)
    description = str(getattr(error, "description", error)).lower()
    if code not in (400, 403):
        return False
    if "chat not found" in description or "message thread not found" in description:
        return False
    return True


# -- timing -------------------------------------------------------------------------
class Timing:
    """Per-turn phase marks (seconds since the Telegram update arrived), logged
    as one INFO line when the turn ends: where the bot's own latency goes."""

    def __init__(self, t0=None):
        self.t0 = t0 or time.time()
        self.marks = collections.OrderedDict()
        self.lock = threading.Lock()

    def mark(self, name, once=True):
        with self.lock:
            if once and name in self.marks:
                return
            self.marks[name] = time.time() - self.t0

    def summary(self):
        with self.lock:
            return " ".join(f"{k}={v:.2f}" for k, v in self.marks.items())


# -- one Muse turn ---------------------------------------------------------------
class Turn:
    """A message sent to Muse, with permanent replies and one chat status."""

    def __init__(self, bot, chat_id, session_id, title, thread_id=_CURRENT_ROUTE):
        self.bot = bot
        self.chat_id = chat_id
        current_thread = getattr(bot, "current_thread_id", lambda _chat_id: None)
        effective_thread = getattr(bot, "effective_thread_id", None)
        route_key = getattr(bot, "route_key", Bot.route_key)
        candidate = current_thread(chat_id) if thread_id is _CURRENT_ROUTE else thread_id
        self.thread_id = effective_thread(chat_id, candidate) if effective_thread else candidate
        self.route_key = route_key(chat_id, self.thread_id)
        self.session_id = session_id
        self.title = title
        self.profile = getattr(bot, "profile", None)
        self.muse = getattr(bot, "muse", None)
        self.status_msg_id = None
        self.user_seq = None
        self.parts = collections.OrderedDict()   # message id -> text so far
        self.status = "⏳ Muse 正在处理…"
        self.started = bot.clock()
        self.last_edit = 0.0
        self.last_delta = 0.0
        self.status_shown = None
        self.dirty = False
        self.cancel_requested = False
        self.stop_waiting = False
        self.stop_callback_data = None
        self.typing_stop = threading.Event()
        self.typing_thread = None
        self.finished = False
        self.delivering = False  # finish_turn is sending the reply: monitor must not forward it too
        self.recheck_requested = False
        self.app_status = None    # the Muse app's live status line, preferred over our labels
        self.seen_work = False
        self.lock = threading.Lock()
        self.edit_lock = threading.Lock()   # no streaming edit can land after the final one
        self.timing = Timing()
        # Media sent live is deduplicated against the turn-end history sweep.
        self.live_seen = set()     # paths seen in delta.presentation
        self.live_order = []       # paths sent live, in order
        self.main_events = threading.Event()   # the turn's own subscription is delivering
        self._part_keys = {}     # alternate message id -> canonical parts key (see _part_key)
        self.live_sent_keys = set()  # parts keys already sent to Telegram
        self.live_texts = []     # reply texts sent live, for the end-of-turn sweep
        self.live_matched = []   # seqs of live-sent replies matched in history
        self.key_mine = {}       # parts key -> owned by this turn (decided at first sight)

    def _message_is_mine(self, key):
        """A live message belongs to the turn that was newest when it started.

        Interjections get their own turn while the previous one keeps running;
        both subscribe to the same session, so the same reply would otherwise be
        delivered twice. Decide once, at first sight of the message."""
        if key not in self.key_mine:
            latest = getattr(self.bot, "last_user_seq", {}).get(self.route_key)
            self.key_mine[key] = (self.user_seq is None or latest is None
                                  or latest == self.user_seq)
        return self.key_mine[key]

    def _part_key(self, p):
        """One parts key per message, whatever id a delta carries.

        A message's start may carry message_id while its appends/done carry
        message_seq (or vice versa): keying parts on the raw id splits one
        message into two parts, duplicating it on message_done (full text
        set on one key, the partial kept on the other) and truncating it
        on a resubscription restart (reset hits the wrong key). Both ids
        seen on one event name the same message, so they map to one
        canonical key; the first id seen wins. Keys are namespaced by
        field (message_id:9 vs message_seq:9): a seq reused after a
        resubscribe must not merge into an earlier message sharing the
        bare string. _part_keys lives on the per-turn TurnState, so a
        new turn starts with a fresh map (the resubscribe reset)."""
        ids = []
        for field in ("message_id", "message_seq"):
            v = p.get(field)
            if v is not None:
                ids.append(f"{field}:{v}")
        for i in ids:
            if i in self._part_keys:
                canon = self._part_keys[i]
                for j in ids:
                    self._part_keys[j] = canon
                return canon
        canon = ids[0] if ids else "m"
        for i in ids:
            self._part_keys[i] = canon
        return canon

    def take_recheck(self):
        """run_wait polls this: True once after someone asked to re-check the server."""
        if self.recheck_requested:
            self.recheck_requested = False
            return True
        return False

    def on_event(self, line):
        """Live chat.subscribe record (subscription thread)."""
        route_context = getattr(self.bot, "route_context", None)
        if route_context is None:
            return self._on_event(line)
        with route_context(self.chat_id, self.thread_id):
            return self._on_event(line)

    def _on_event(self, line):
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            return
        name = event_name(ev) or ""
        p = _payload(ev)
        if name == "delta.text_append" or name.startswith("delta.message"):
            if not self._message_is_mine(self._part_key(p)):
                return          # another (newer) turn owns this message
        tm = self.timing
        tm.mark("first_event")
        if name == "agent.status" and p.get("activity_code") not in (None, "online"):
            tm.mark("first_status")
        elif name.startswith("delta.text"):
            tm.mark("first_delta")
        elif name == "delta.presentation":
            tm.mark("presentation_seen")
            if getattr(self.bot, "status_owner", None) and self.bot.status_owner(self):
                try:
                    self.bot.live_media(self, ev)
                except Exception as e:  # noqa: BLE001
                    log.warning("live media: %s", e)
        finished_text = None
        with self.lock:
            if name == "delta.text_append":
                key = self._part_key(p)
                self.parts[key] = self.parts.get(key, "") + str(p.get("text") or "")
                self.last_delta = time.monotonic()
                self.dirty = True
            elif name == "delta.message_start":
                # a re-subscription may restart the stream of a message: start it over
                key = self._part_key(p)
                if key in self.parts:
                    self.parts[key] = ""
            elif name == "delta.message_done":
                key = self._part_key(p)
                full = p.get("content") or p.get("display_text") or p.get("text")
                if isinstance(full, str) and full.strip():
                    self.parts[key] = full
                    self.dirty = True
                    finished_text = (key, full, p)
                self.last_delta = time.monotonic()
            elif not self.cancel_requested:
                st = status_from_event(ev)
                online = name == "agent.status" and p.get("activity_code") == "online"
                if name == "agent.status" and st and not online:
                    self.seen_work = True
                if online and not self.seen_work:
                    st = None     # the replayed idle state from before this turn started
                if name == "agent.status" and st:
                    self.app_status = st
                elif self.app_status and not name.startswith("approvals"):
                    st = None     # the app's own status wins over derived tool labels
                if st and st != self.status:
                    self.status = st
                    self.dirty = True
        if finished_text is not None:
            send = getattr(self.bot, "send_live_reply", None)
            if send is not None:
                send(self, finished_text[0], finished_text[1], finished_text[2])
        self.maybe_edit()

    def set_partial_from_history(self, events):
        """Fallback when no live deltas arrive (side chats): partial replies from history."""
        texts = collections.OrderedDict()
        for e in events:
            if (e.get("seq") or 0) > (self.user_seq or 0) and e.get("event_name") == "message.assistant":
                t = ev_text(e)
                if t:
                    key = str(_payload(e).get("message_id") or e.get("seq"))
                    texts[key] = t
                    # keep live deltas for this message on the same parts key
                    for field in ("message_id", "message_seq"):
                        v = _payload(e).get(field)
                        if v is not None:
                            self._part_keys[f"{field}:{v}"] = key
        if texts:
            with self.lock:
                if list(texts.values()) != list(self.parts.values()):
                    self.parts = texts
                    self.dirty = True

    def body(self):
        """Assemble text received for this turn."""
        from ..wait import clean_text
        with self.lock:
            texts = list(self.parts.values())
        return clean_text("\n\n".join(t for t in texts if t.strip()).strip())

    def render_status(self):
        elapsed = fmt_secs(self.bot.clock() - self.started)
        return f"{self.status} · {elapsed}"

    def maybe_edit(self, force=False):
        """Keep the chat's status line moving; nothing streams into a bubble.

        Replies are permanent messages now, so the only editable message left
        is the status bubble the bot owns for this chat."""
        if self.finished:
            return
        owner = getattr(self.bot, "status_owner", None)
        if owner is None:       # a bare TurnState (unit tests) has no status bubble
            self.dirty = False
            return
        now = self.bot.clock()
        interval = max(PREVIEW_MIN_INTERVAL, self.bot.edit_interval)
        if not force and (not self.dirty or now - self.last_edit < interval):
            return
        with self.edit_lock:
            if self.finished:
                return
            cur = owner(self)
            if cur is None:     # an interjection took the chat's status over
                self.dirty = False
                return
            text = self.render_status()
            if text == cur.get("text"):
                self.dirty = False
                return
            try:
                self.bot.edit_plain(self.chat_id, cur["id"], text,
                                    markup=self.bot.turn_stop_markup(self),
                                    replaceable_key=f"status:{self.chat_id}")
            except Exception as error:  # noqa: BLE001 - retry on the next tick
                log.warning("status preview edit failed chat=%s: %s", self.chat_id, error)
                self.dirty = True
                return
            cur["text"] = text
            self.status_shown = text
            self.last_edit = now
            self.dirty = False

    def finish(self):
        """Stop status edits and wait for an in-flight edit before turn cleanup."""
        with self.edit_lock:
            self.finished = True

    def should_stop(self):
        return self.stop_waiting


# -- media Muse shows in the chat ----------------------------------------------------
MEDIA_EVENTS = ("message.assistant", "delta.presentation")


def media_from_events(events, after_seq=0, upto=None):
    """[(seq, resource)] for files Muse showed after AFTER_SEQ (<= UPTO), oldest
    first: image/video/audio/file presentations (delta.presentation, e.g. a
    generated image) and sandbox files referenced by replies.

    One entry per file occurrence: the same canonical file (sandbox:// and
    /media/raw/ spellings are one file) referenced again with no user
    message in between is the same occurrence; referenced again after a
    user message it is a rebuilt file and gets its own entry. Grouping by
    "is there a user seq between the two references" is stable across
    history window sizes -- a window holding both references also holds
    everything between them -- unlike deriving an absolute turn anchor
    from whatever the window happens to contain.
    """
    ordered = sorted(events, key=lambda e: e.get("seq") or 0)
    user_seqs = sorted(e.get("seq") or 0 for e in ordered
                       if e.get("event_name") == "message.user")
    out, last_seen = [], {}     # identity -> seq of its latest occurrence kept
    for e in ordered:
        seq = e.get("seq") or 0
        if seq <= (after_seq or 0) or (upto is not None and seq > upto):
            continue
        if e.get("event_name") not in MEDIA_EVENTS:
            continue
        for r in backend.event_resources(e):
            identity = backend.resource_identity(r)
            prev = last_seen.get(identity)
            if prev is not None and not any(prev < u < seq for u in user_seqs):
                continue        # same occurrence, second reference/spelling
            last_seen[identity] = seq
            out.append((seq, r))
    return out


def media_name(r):
    return os.path.basename(str(r.get("path") or "").split("?")[0].rstrip("/")) or "file"


def media_label(r):
    label = str(r.get("label") or "").strip()
    return label if label and label != media_name(r) else ""


# -- the bot ----------------------------------------------------------------------
def _on_off_state(value, default=False):
    """Parse a persisted on/off value like auto_allow_once_setting parses config.

    A bool wins; a string is on only for the CLI's on-words ("on", "1",
    "true", "yes", "always"). In particular the strings "false"/"off" are
    off, unlike bool("false") which is True.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in backend.AUTO_ALLOW_ONCE_ON


class _InFlightClaim:
    """One in-progress approve_forever decision for one approval id.

    `event` is set by the owning thread when it resolves the claim
    (decided, failed, or no decision). `decision` is set only by the
    owner, before the event, when it decided. `superseded` is set by a
    waiter that timed out and took over: the superseded owner must not
    record a decision, discard the new owner's claim, or return done.
    A hung decide call that later completes server-side cannot be
    unsent; the flag only stops the client double-recording it.
    """

    __slots__ = ("event", "decision", "failed", "superseded")

    def __init__(self):
        self.event = threading.Event()
        self.decision = None
        self.failed = False
        self.superseded = False


class Bot:
    def __init__(self, api, muse=None, home=None, sync=False, clock=time.time,
                 auth_notice_delay=60.0):
        self.api = api
        self.home = home or backend.config_dir()       # where telegram.json lives (fixed)
        self.conf = read_json(config_path(self.home))
        self.state = read_json(state_path(self.home))
        self.sync = sync                          # tests: run everything inline
        self.clock = clock
        self.auth_notice_delay = auth_notice_delay
        self.edit_interval = EDIT_INTERVAL
        self.lock = threading.RLock()
        self._route_local = threading.local()
        self.topic_locks = {}
        self.pending_topics = {}
        self._unpersisted_topics = set()
        self._auth_notice_timer = None
        self._auth_notice_generation = 0
        self._auth_notice_sending = None
        self._auth_recovered_during_notice = False
        self.delivery_locks = {}   # route key -> lock; replies and status changes serialize
        self.media_send_queues = {}  # route key -> FIFO of media jobs
        self.media_send_active = set()
        self._pending_media = set()  # claims reserved but not actually delivered
        self._instance_lock = None   # held flock fd while run() is active
        self.muse = muse or Muse()
        self.muse.on_auth_error = self.auth_problem
        self.muse.on_auth_ok = self.auth_ok
        self.muse.on_down = self.muse_down
        self.muse.on_up = self.muse_up
        self.callbacks = collections.OrderedDict()
        self.panel_prompts = {}  # one addressed input prompt per (chat, user)
        self.turns = {}            # chat_id -> Turn
        self.statuses = {}         # chat_id -> {"id": msg_id, "text": shown, "turn": Turn}
        self.last_user_seq = {}    # chat_id -> seq of the newest message sent to Muse
        self.user_seqs = {}        # session_id -> [seq of every user message, sorted]
        self.inflight_turns = []   # all turns, including interjections in the same chat
        self.turn_threads = set()
        self.profile_muses = {}
        self.queues = collections.defaultdict(collections.deque)
        self.workers = {}
        from concurrent.futures import ThreadPoolExecutor
        self.media_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tg-dl")  # concurrent downloads
        self.media_send_pool = (None if sync else ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="tg-media-send"))
        self.login_request = None   # (profile, monotonic deadline) in the owner’s private chat
        self.claimed = set()       # approval ids already being decided
        self.decided_approvals = {}  # approval_id -> decision, decided in this process
        self._inflight_claims = {}  # approval_id -> _InFlightClaim being decided
        self.claim_wait_seconds = 15.0  # bound for waiting on another thread's claim
        self.notified = set()      # approval ids already announced
        self.warned_no_forever = set()  # approval ids already warned about (warning only)
        self.auto_log = []         # (time, approval_id, title, decision, kind, scope) auto-approved
        self.monitors = {}
        self.background_sweep_interval = BACKGROUND_SWEEP
        self._sweep_stop = threading.Event()
        self._sweep_thread = None
        self._background_locks = {}  # session_id -> lock serializing background checks
        self._writing_seen = {}    # (session, seq) -> (text, first_seen clock)
        self.watch_buf = []
        self.watch_last = 0.0
        self.pool = None if sync else ThreadPoolExecutor(max_workers=4, thread_name_prefix="tg-cmd")
        self.stopping = False
        self.restart_hook = None
        self.state.setdefault("chats", {})
        self.state.setdefault("dm_chats", {})
        self.state.setdefault("topic_chats", {})
        self.state.setdefault("watermarks", {})
        self.state.setdefault("auto_approve", True)   # the user's rule: never block Muse
        self.state.setdefault("auto_allow_once", False)  # fallback toggle, default off
        self.state.setdefault("watch", False)
        self.state.setdefault("sent_media", [])
        self.state.setdefault("media_claims", [])
        self.state.setdefault("media_failures", {})
        self.state.setdefault("sent_ledger", {})
        prof = self.state.get("profile")
        if prof and prof != backend.active_profile():
            try:
                backend.activate_profile(backend.validate_profile_name(prof))
            except ValueError:
                pass
        self.state["profile"] = backend.active_profile()
        self.prune_command_topics()
        self.migrate_legacy_ledger()
        self.migrate_legacy_media_claims()
        self.prune_ledger()

    # -- config / state -------------------------------------------------------
    @property
    def allowed(self):
        ids = set(int(x) for x in self.conf.get("allowed_user_ids") or [])
        if self.conf.get("owner_id"):
            ids.add(int(self.conf["owner_id"]))
        return ids

    @property
    def owner(self):
        o = self.conf.get("owner_id")
        return int(o) if o else None

    @property
    def profile(self):
        return backend.active_profile()

    @property
    def auto_approve(self):
        return self.auto_approve_for(self.muse.config())

    def auto_approve_for(self, cfg):
        enabled, source = backend.cli.auto_approve_setting(cfg)
        if source.startswith("config ") and "auto_approve" not in cfg:
            return _on_off_state(self.state.get("auto_approve"), True)
        return enabled

    def private_topics_enabled(self):
        return private_topics_enabled(self.state)

    @property
    def auto_allow_once(self):
        return _on_off_state(self.state.get("auto_allow_once", False), False)

    def save_state(self):
        with self.lock:
            write_private_json(state_path(self.home), self.state)

    def prune_command_topics(self):
        topics = self.state.get("topic_chats", {}).get(self.profile, {})
        commands = {name[4:] for name in dir(self) if name.startswith("cmd_")}
        changed = False
        for chat_id, entries in list(topics.items()):
            for thread_id, topic in list(entries.items()):
                if topic.get("session_id"):
                    continue
                title = str(topic.get("telegram_title") or topic.get("title") or "").strip()
                command = title.split(None, 1)[0].split("@", 1)[0].removeprefix("/").lower()
                if title.startswith("/") and command in commands:
                    del entries[thread_id]
                    changed = True
            if not entries:
                del topics[chat_id]
        if changed:
            if not topics:
                self.state.get("topic_chats", {}).pop(self.profile, None)
            self.save_state()

    @staticmethod
    def route_key(chat_id, thread_id=None):
        return chat_id if thread_id is None else (chat_id, thread_id)

    def current_thread_id(self, chat_id=None):
        route = getattr(self._route_local, "route", None)
        if route is None or (chat_id is not None and route[0] != chat_id):
            return None
        return route[1]

    def effective_thread_id(self, chat_id, thread_id=_CURRENT_ROUTE):
        resolved = self.current_thread_id(chat_id) if thread_id is _CURRENT_ROUTE else thread_id
        return resolved if _valid_side_thread_id(resolved) else None

    @contextmanager
    def route_context(self, chat_id, thread_id=None):
        previous = getattr(self._route_local, "route", None)
        self._route_local.route = (chat_id, thread_id)
        try:
            yield
        finally:
            if previous is None:
                try:
                    del self._route_local.route
                except AttributeError:
                    pass
            else:
                self._route_local.route = previous

    def _run_in_route(self, chat_id, thread_id, fn):
        with self.route_context(chat_id, thread_id):
            return fn()

    def _topic_state(self, chat_id, thread_id, create=False):
        profiles = self.state.setdefault("topic_chats", {})
        chats = profiles.setdefault(self.profile, {}) if create else profiles.get(self.profile, {})
        topics = chats.setdefault(str(chat_id), {}) if create else chats.get(str(chat_id), {})
        key = str(thread_id)
        topic = topics.get(key)
        if topic is None and create:
            now = self.clock()
            topic = {"session_id": None, "title": f"话题 {thread_id}",
                     "created_at": now, "updated_at": now, "status": "open"}
            topics[key] = topic
        return topic

    def chat_state(self, chat_id, thread_id=_CURRENT_ROUTE):
        thread_id = self.effective_thread_id(chat_id, thread_id)
        if thread_id is not None:
            with self.lock:
                pending = self._pending_topic(self._topic_marker(chat_id, thread_id))
                topic = self._topic_state(chat_id, thread_id)
                if topic is None:
                    if pending is not None:
                        return {**pending, "thread_id": thread_id}
                    return {"session_id": None, "title": f"话题 {thread_id}",
                            "thread_id": thread_id}
                return {**topic, "thread_id": thread_id}
        if not private_topics_enabled(self.state):
            # Topics off: classic mode, the DM itself can switch between
            # Main and side chats via 聊天管理.
            with self.lock:
                chat = self.state.get("chats", {}).get(self.profile, {}).get(str(chat_id)) or {}
            return {"session_id": chat.get("session_id"),
                    "title": chat.get("title") or "主聊天", "thread_id": None}
        return {"session_id": None, "title": "主对话（General）", "thread_id": None}

    def remember_main_chat(self, chat_id):
        """Persist an allowlisted private DM as a Main delivery destination."""
        with self.lock:
            chats = self.state.setdefault("dm_chats", {}).setdefault(self.profile, {})
            key = str(chat_id)
            if key in chats:
                return
            chats[key] = {"last_seen": self.clock()}
            try:
                self.save_state()
            except OSError as error:
                log.warning("cannot persist Main DM route chat=%s: %s", chat_id, error)

    def topic_lock(self, chat_id, thread_id, profile=None):
        key = (profile or self.profile, str(chat_id), str(thread_id))
        with self.lock:
            return self.topic_locks.setdefault(key, threading.RLock())

    def _topic_marker(self, chat_id, thread_id):
        return (self.profile, str(chat_id), str(thread_id))

    def _pending_topic(self, marker):
        pending = self.pending_topics.get(marker)
        if pending is None:
            return None
        updated_at = pending.get("updated_at", pending.get("created_at"))
        if not isinstance(updated_at, (int, float)) or self.clock() - updated_at > PENDING_TOPIC_TTL:
            self.pending_topics.pop(marker, None)
            return None
        return pending

    def ensure_topic_session(self, chat_id, thread_id, first_text=None, force_new=False):
        if thread_id is None:
            return self.chat_state(chat_id, None)
        lock = self.topic_lock(chat_id, thread_id)
        with lock:
            marker = self._topic_marker(chat_id, thread_id)
            topic = self._topic_state(chat_id, thread_id)
            created_topic = topic is None
            pending = self._pending_topic(marker)
            if created_topic:
                if pending is not None:
                    topic = dict(pending)
                else:
                    now = self.clock()
                    topic = {"session_id": None, "title": f"话题 {thread_id}",
                             "created_at": now, "updated_at": now, "status": "open"}
            elif pending is not None and not topic.get("session_id"):
                topic.update({key: value for key, value in pending.items()
                              if key != "thread_id"})
            if topic.get("session_id") and not force_new:
                if marker in self._unpersisted_topics:
                    try:
                        self.save_state()
                    except Exception as error:
                        raise RuntimeError(f"侧边话题映射写入失败，请稍后重试：{error}") from error
                    self._unpersisted_topics.discard(marker)
                    self.pending_topics.pop(marker, None)
                return {**topic, "thread_id": thread_id}
            summary = " ".join(str(first_text or "").split())[:80].strip()
            topic_title = str(topic.get("telegram_title") or "").strip()
            legacy_title = _saved_side_title(topic.get("title"), thread_id)
            title = (summary or topic_title or f"话题 {thread_id}") if force_new else (
                topic_title or legacy_title)
            if not title or title == f"话题 {thread_id}":
                title = summary or f"话题 {thread_id}"
            try:
                with self.muse.gw() as gateway:
                    result = backend.session_start(gateway, title)
                session_id = (result.get("session_id") or result.get("id")
                              or (result.get("session") or {}).get("session_id"))
                if not session_id:
                    raise RuntimeError("Muse 未返回 side session ID")
                topic.update(session_id=session_id, title=title, updated_at=self.clock())
                topic["side_session_enabled"] = True
                if created_topic:
                    stored = self._topic_state(chat_id, thread_id, create=True)
                    stored.update(topic)
                    topic = stored
                try:
                    self.save_state()
                except Exception:
                    self._unpersisted_topics.add(marker)
                    raise
                self._unpersisted_topics.discard(marker)
                self.pending_topics.pop(marker, None)
            except Exception as error:
                if not topic.get("session_id"):
                    if not created_topic:
                        topic["updated_at"] = self.clock()
                        self.pending_topics[marker] = dict(topic)
                    profiles = self.state.get("topic_chats", {})
                    chats = profiles.get(self.profile, {})
                    topics = chats.get(str(chat_id), {})
                    removed = topics.pop(str(thread_id), None) is not None
                    if not topics:
                        chats.pop(str(chat_id), None)
                    if not chats:
                        profiles.pop(self.profile, None)
                    if removed:
                        try:
                            self.save_state()
                        except Exception as save_error:
                            log.warning("cannot remove failed topic mapping chat=%s thread=%s: %s",
                                        chat_id, thread_id, save_error)
                log.exception("topic session start failed chat=%s thread=%s", chat_id, thread_id)
                raise RuntimeError(f"侧边话题会话创建失败，请稍后重试：{error}") from error
        self.ensure_monitors()
        return {**topic, "thread_id": thread_id}

    def set_chat(self, chat_id, session_id, title, thread_id=_CURRENT_ROUTE):
        thread_id = self.effective_thread_id(chat_id, thread_id)
        if thread_id is not None:
            with self.lock:
                topic = self._topic_state(chat_id, thread_id, create=True)
                mapped_title = (topic.get("telegram_title") or f"话题 {thread_id}") \
                    if session_id is None else (title or f"话题 {thread_id}")
                topic.update(session_id=session_id, title=mapped_title,
                             updated_at=self.clock())
                if session_id:
                    topic["side_session_enabled"] = True
                self.save_state()
            self.ensure_monitors()
            return
        with self.lock:
            self.state["chats"].setdefault(self.profile, {})[str(chat_id)] = {
                "session_id": session_id,
                "title": title or ("分支聊天" if session_id else "主聊天")}
            self.save_state()
        self.ensure_monitors()

    def unbind_topic_session(self, chat_id, thread_id, expected_session_id=None):
        with self.lock:
            topic = self._topic_state(chat_id, thread_id)
            if topic is None:
                return False
            current_session = topic.get("session_id")
            if expected_session_id is not None and current_session != expected_session_id:
                return False
            topic.update(session_id=None,
                         title=topic.get("telegram_title") or f"话题 {thread_id}",
                         side_session_enabled=bool(topic.get("side_session_enabled") or current_session),
                         updated_at=self.clock())
            self.save_state()
        self.ensure_monitors()
        return True

    def record_topic_service(self, chat_id, msg):
        thread_id = _topic_thread_id(msg)
        if thread_id is None:
            return False
        services = ("forum_topic_created", "forum_topic_edited",
                    "forum_topic_closed", "forum_topic_reopened")
        service = next((name for name in services if isinstance(msg.get(name), dict)), None)
        if service is None:
            return False
        detail = msg[service]
        with self.lock:
            marker = self._topic_marker(chat_id, thread_id)
            pending = self._pending_topic(marker)
            topic = self._topic_state(chat_id, thread_id)
            if topic is None:
                if pending is None:
                    now = self.clock()
                    pending = {"session_id": None, "title": f"话题 {thread_id}",
                               "created_at": now, "updated_at": now, "status": "open"}
                title = detail.get("name")
                if isinstance(title, str):
                    pending["telegram_title"] = title[:120]
                    pending["title"] = title[:120] or f"话题 {thread_id}"
                if service == "forum_topic_closed":
                    pending["status"] = "closed"
                elif service in ("forum_topic_created", "forum_topic_reopened"):
                    pending["status"] = "open"
                pending["updated_at"] = self.clock()
                for old_marker, old_topic in list(self.pending_topics.items()):
                    if pending["updated_at"] - old_topic.get("updated_at", 0) > PENDING_TOPIC_TTL:
                        self.pending_topics.pop(old_marker, None)
                if marker not in self.pending_topics and len(self.pending_topics) >= PENDING_TOPIC_LIMIT:
                    oldest = min(self.pending_topics, key=lambda key:
                                 self.pending_topics[key].get("updated_at", 0))
                    self.pending_topics.pop(oldest, None)
                self.pending_topics[marker] = pending
                return True
            title = detail.get("name")
            if isinstance(title, str):
                topic["telegram_title"] = title[:120]
                topic["title"] = title[:120] or f"话题 {thread_id}"
            if service == "forum_topic_closed":
                topic["status"] = "closed"
            elif service in ("forum_topic_created", "forum_topic_reopened"):
                topic["status"] = "open"
            topic["updated_at"] = self.clock()
            self.save_state()
        log.info("topic service %s chat=%s thread=%s title=%r", service, chat_id, thread_id,
                 topic.get("title"))
        return True

    def watermark(self, session_id, profile=None):
        return self.state["watermarks"].get(profile or self.profile, {}).get(session_id or MAIN)

    def set_watermark(self, session_id, seq, profile=None):
        if seq is None:
            return
        with self.lock:
            wm = self.state["watermarks"].setdefault(profile or self.profile, {})
            key = session_id or MAIN
            if key not in wm or seq > (wm.get(key) or 0):
                wm[key] = seq
                self.save_state()

    def _ledger_bucket(self, session_id, profile=None, create=False):
        prof, sid = profile or self.profile, session_id or MAIN
        ledger = self.state.setdefault("sent_ledger", {})
        profiles = ledger.setdefault(prof, {}) if create else ledger.get(prof, {})
        if not isinstance(profiles, dict):
            if not create:
                return None
            profiles = ledger[prof] = {}
        bucket = profiles.get(sid)
        if bucket is None and create:
            bucket = profiles[sid] = {"entries": {}}
        if bucket is not None:
            bucket.setdefault("entries", {})
        return bucket

    def migrate_legacy_ledger(self):
        """Convert persisted per-profile watermarks to a one-time ledger boundary."""
        changed = False
        with self.lock:
            for profile, sessions in (self.state.get("watermarks") or {}).items():
                if not isinstance(sessions, dict):
                    continue
                for session_id, seq in sessions.items():
                    try:
                        seq = int(seq)
                    except (TypeError, ValueError):
                        continue
                    bucket = self._ledger_bucket(None if session_id == MAIN else session_id,
                                                 profile, create=True)
                    if not bucket.get("legacy_migrated"):
                        bucket["legacy_through"] = seq
                        bucket["legacy_sent_at"] = self.clock()
                        bucket["legacy_migrated"] = True
                        changed = True
            if changed:
                self.save_state()
        return changed

    def seed_ledger(self, session_id, seq, profile=None):
        """Set the legacy/history boundary used when a session is first observed."""
        if seq is None:
            return
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return
        with self.lock:
            bucket = self._ledger_bucket(session_id, profile, create=True)
            bucket["legacy_through"] = max(int(bucket.get("legacy_through", 0)), seq)
            bucket["legacy_sent_at"] = self.clock()
            bucket["legacy_migrated"] = True
            self.save_state()

    def ledger_sent(self, session_id, seq, chat_id=None, profile=None, chunk=None):
        """Whether this sequence (or one of its text chunks) was delivered."""
        if seq is None:
            return False
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return False
        with self.lock:
            bucket = self._ledger_bucket(session_id, profile)
            if not bucket:
                return False
            if seq <= int(bucket.get("legacy_through", 0)):
                return True
            entry = bucket.get("entries", {}).get(str(seq))
            if not isinstance(entry, dict):
                return False
            targets = entry.get("targets", {})
            target_entries = ([targets.get(str(chat_id))] if chat_id is not None
                              else list(targets.values()))
            for target in target_entries:
                if not isinstance(target, dict):
                    continue
                if chunk is None and target.get("complete"):
                    return True
                if chunk is not None and (target.get("complete") or chunk in target.get("chunks", [])):
                    return True
            return False

    def mark_ledger_sent(self, session_id, seq, chat_id=None, profile=None, chunk=None,
                         complete=True, sent_at=None):
        """Persist one successful send/chunk with its actual delivery timestamp."""
        if seq is None:
            return
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return
        with self.lock:
            bucket = self._ledger_bucket(session_id, profile, create=True)
            entries = bucket.setdefault("entries", {})
            timestamp = self.clock() if sent_at is None else sent_at
            entry = entries.setdefault(str(seq), {"sent_at": timestamp, "targets": {}})
            entry["sent_at"] = timestamp
            target_key = str(chat_id) if chat_id is not None else "<no-chat>"
            target = entry.setdefault("targets", {}).setdefault(
                target_key, {"complete": False, "chunks": []})
            if chunk is not None and chunk not in target["chunks"]:
                target["chunks"].append(chunk)
            if complete:
                target["complete"] = True
            self.save_state()

    def prune_ledger(self, now=None):
        """Discard per-sequence delivery records older than seven days."""
        now = self.clock() if now is None else now
        cutoff = now - SENT_LEDGER_RETENTION
        removed = False
        with self.lock:
            for sessions in self.state.setdefault("sent_ledger", {}).values():
                if not isinstance(sessions, dict):
                    continue
                for bucket in sessions.values():
                    if not isinstance(bucket, dict):
                        continue
                    entries = bucket.setdefault("entries", {})
                    for seq, entry in list(entries.items()):
                        if float(entry.get("sent_at", 0)) < cutoff:
                            del entries[seq]
                            removed = True
            if removed:
                self.save_state()
        return removed

    def session_busy(self, session_id):
        # finished turns stay busy while finish_turn is delivering: the
        # monitor must not forward the same reply in parallel.
        return any(t.session_id == session_id and (not t.finished or t.delivering)
                   for t in self.all_turns())

    def all_turns(self):
        return list(dict.fromkeys([*self.inflight_turns, *self.turns.values()]))

    def register_turn(self, turn):
        with self.lock:
            self.inflight_turns.append(turn)
            self.turns[turn.route_key] = turn

    def unregister_turn(self, turn):
        with self.lock:
            if turn in self.inflight_turns:
                self.inflight_turns.remove(turn)
            if self.turns.get(turn.route_key) is turn:
                previous = next((t for t in reversed(self.inflight_turns)
                                 if t.route_key == turn.route_key and not t.finished), None)
                if previous is None:
                    self.turns.pop(turn.route_key, None)
                else:
                    self.turns[turn.route_key] = previous

    def turn_muse(self, profile, cfg):
        if profile == self.profile and self.muse.config() == cfg:
            return self.muse
        with self.lock:
            client = self.profile_muses.get(profile)
            if client is None:
                client = Muse(connector=self.muse.connector, cfg=dict(cfg))
                self.profile_muses[profile] = client
                client.on_auth_error = self.auth_problem
                client.on_auth_ok = self.auth_ok
                client.on_down = self.muse_down
                client.on_up = self.muse_up
            else:
                old = client.cfg or {}
                ident = lambda c: (c.get("cookies_file"), c.get("vm_id"), c.get("node_id"))
                if ident(old) != ident(cfg):
                    busy = any(getattr(t, "muse", None) is client and not t.finished
                               for t in self.all_turns())
                    if busy:
                        client = Muse(connector=self.muse.connector, cfg=dict(cfg))
                        client.on_auth_error = self.auth_problem
                        client.on_auth_ok = self.auth_ok
                        client.on_down = self.muse_down
                        client.on_up = self.muse_up
                        self.profile_muses[profile] = client
                    else:
                        client.reset()
                        client.cfg = dict(cfg)
                else:
                    client.cfg = dict(cfg)
            return client

    # -- telegram output ------------------------------------------------------
    def send(self, chat_id, text, markup=None, html=True, reply_to=None, silent=False,
             _ledger=None, _chunk_offset=0, _complete_ledger=True,
             thread_id=_CURRENT_ROUTE):
        """Send text (split when long). html=True: TEXT is HTML; "md": Markdown,
        converted; False: plain. Falls back to plain text on a parse error.
        Returns the last message id."""
        mid = None
        pieces = split_text(text) if len(text) > CHUNK else [text]
        failures = []
        for i, piece in enumerate(pieces):
            chunk_index = _chunk_offset + i
            if _ledger and self.ledger_sent(_ledger["session_id"], _ledger["seq"],
                                            chat_id=chat_id, profile=_ledger["profile"],
                                            chunk=chunk_index):
                continue
            last = i == len(pieces) - 1
            try:
                mid = self._send_one(chat_id, piece, markup if last else None,
                                     html, reply_to, silent,
                                     self.effective_thread_id(chat_id, thread_id))
            except Exception as error:  # noqa: BLE001 - continue after definite, skippable rejects
                if not _skippable_chunk_error(error):
                    log.warning("Telegram text chunk send failed %d/%d chat=%s: %s",
                                i + 1, len(pieces), chat_id, error)
                    raise
                failures.append(error)
                log.warning("skipping rejected Telegram text chunk %d/%d chat=%s: %s",
                            i + 1, len(pieces), chat_id, error)
                continue
            if _ledger:
                self.mark_ledger_sent(_ledger["session_id"], _ledger["seq"], chat_id=chat_id,
                                      profile=_ledger["profile"], chunk=chunk_index, complete=False)
        if failures:
            raise failures[0]
        if _ledger and _complete_ledger:
            self.mark_ledger_sent(_ledger["session_id"], _ledger["seq"], chat_id=chat_id,
                                  profile=_ledger["profile"], complete=True)
        return mid

    def _send_one(self, chat_id, text, markup, html, reply_to, silent, thread_id=None):
        kw = {"chat_id": chat_id, "reply_markup": markup, "reply_to_message_id": reply_to,
              "disable_web_page_preview": True, "disable_notification": True if silent else None,
              **_thread_params(thread_id)}
        if html:
            body = md_to_html(text) if html == "md" else text
            if len(body) <= 4096 or len(_strip_tags(body)) <= 4096:
                try:
                    return self.api.call("sendMessage", text=body, parse_mode="HTML", **kw)["message_id"]
                except TelegramError as e:
                    if not e.parse_error:
                        raise
            text = _strip_tags(body)
        for start in range(0, max(1, len(text)), 4096):
            kw["reply_markup"] = markup if start + 4096 >= len(text) else None
            mid = self.api.call("sendMessage", text=text[start:start + 4096], **kw)["message_id"]
        return mid

    def send_md(self, chat_id, text, markup=None, **kw):
        return self.send(chat_id, text, markup, html="md", **kw)

    def edit(self, chat_id, msg_id, text, markup=None, html="md", replaceable_key=None):
        """Edit a message, HTML first with plain fallback; ignores 'not modified'."""
        def call_edit(**params):
            call_replaceable = getattr(self.api, "call_replaceable", None)
            if replaceable_key and call_replaceable:
                return call_replaceable("editMessageText", replace_key=replaceable_key, **params)
            return self.api.call("editMessageText", **params)

        try:
            if html:
                body = md_to_html(text) if html == "md" else text
                if len(body) <= 4096 or len(_strip_tags(body)) <= 4096:
                    try:
                        call_edit(chat_id=chat_id, message_id=msg_id, text=body,
                                  parse_mode="HTML", reply_markup=markup,
                                  disable_web_page_preview=True)
                        return
                    except TelegramError as e:
                        if not e.parse_error:
                            raise
                text = _strip_tags(body)
            if len(text) > 4096:
                call_edit(chat_id=chat_id, message_id=msg_id, text=text[:4096],
                          disable_web_page_preview=True)
                self.send(chat_id, text[4096:], markup, html=False)
            else:
                call_edit(chat_id=chat_id, message_id=msg_id, text=text,
                          reply_markup=markup, disable_web_page_preview=True)
        except TelegramError as e:
            if not e.not_modified:
                raise

    def edit_plain(self, chat_id, msg_id, text, markup=None, replaceable_key=None):
        self.edit(chat_id, msg_id, text, markup=markup, html=False,
                  replaceable_key=replaceable_key)

    def send_doc(self, chat_id, name, data, caption=None, markup=None, mime=None,
                 thread_id=_CURRENT_ROUTE):
        thread_id = self.effective_thread_id(chat_id, thread_id)
        kind = file_kind(name, mime, len(data))
        try:
            return self.api.send_file(chat_id, name, data, caption=caption, kind=kind,
                                      reply_markup=markup, **_thread_params(thread_id))
        except TelegramError as e:
            if kind != "document":   # a format Telegram will not show inline: send the file
                log.info("%s rejected for %s (%s); sending as a document", kind, name, e)
                return self.api.send_file(chat_id, name, data, caption=caption, kind="document",
                                          reply_markup=markup, **_thread_params(thread_id))
            raise

    def remember_user_seq(self, session_id, seq):
        """Track the user messages that opened turns, so a file can be attached
        to the turn it belongs to however many turns are running."""
        if seq is None:
            return
        with self.lock:
            seqs = self.user_seqs.setdefault(session_id or MAIN, [])
            if seq not in seqs:
                seqs.append(int(seq))
                seqs.sort()
                del seqs[:-200]

    def media_turn_of(self, session_id, seq, fallback=None):
        """The user message a file belongs to: the newest one before its seq.

        Three turns running at once all see the same file at turn end; keying
        the claim on the turn's own user_seq gave each of them its own key and
        the file went out three times."""
        with self.lock:
            seqs = list(self.user_seqs.get(session_id or MAIN) or [])
        if seq is not None:
            earlier = [u for u in seqs if u < seq]
            if earlier:
                return earlier[-1]
        if fallback is not None:
            return fallback
        return seq if seq is not None else 0

    # -- media claims: one persisted record per file occurrence ---------------
    # A file occurrence is identified by whichever stable facts a path knows:
    # the history seq of the message showing it, and/or the user seq of the
    # turn that produced it. The live delta view knows only the turn, the
    # background sweep knows only the seq (plus a turn *hint* derived from
    # its history window), turn-end knows both. The old key embedded the
    # derived turn, so a different history window size derived a different
    # turn and the same file was claimed -- and sent -- again. Now the
    # first claim persists a record; later views resolve to that record by
    # seq alias, turn anchor, or (sweep hint unknown) same canonical path
    # and size with no user message known between, and bind their seq/turn
    # into it. A same-named rebuild in a later turn has a newer turn anchor
    # (or a known user seq between it and the old record) and claims fresh.
    def migrate_legacy_media_claims(self):
        """Seed claim records from pre-fix sent_media keys (profile|chat|
        session|t<turn>|path) so upgrading does not resend the last files."""
        with self.lock:
            if self.state.get("media_claims"):
                return
            records = []
            for key in self.state.get("sent_media", []):
                parts = str(key).split("|", 4)
                if len(parts) != 5 or not parts[3].startswith("t"):
                    continue
                profile, chat_id, session_id, turn, path = parts
                try:
                    turn_seq = int(turn[1:]) or None
                    chat = int(chat_id)
                except ValueError:
                    continue
                identity = backend.resource_identity(path)
                records.append({
                    "key": f"v2|{profile}|{chat}|{session_id}|t{turn_seq or 0}|{identity}",
                    "profile": profile, "chat": chat, "session": session_id,
                    "identity": identity, "seqs": [], "turn_seq": turn_seq,
                    "byte_len": None, "state": "sent", "claimed_at": self.clock()})
            if records:
                self.state["media_claims"] = records[-500:]
                self.state["sent_media"] = [r["key"] for r in records[-500:]]
                self.save_state()

    @staticmethod
    def _byte_len_compatible(record, r):
        known, new = record.get("byte_len"), r.get("byte_len")
        return known is None or new is None or int(known) == int(new)

    def _resolve_media_record(self, chat_id, session_id, seq, r, profile=None,
                              turn_seq=None):
        """The persisted claim record for this file occurrence, or None.

        Caller holds self.lock. TURN_SEQ is a hint when it equals SEQ (the
        sweep could not see the turn's user message in its window): then it
        proves nothing and matching falls back to path+size. A hint older
        than SEQ is a real turn boundary: an old record from before it is a
        previous occurrence, not this one.
        """
        profile = profile or self.profile
        session_id = session_id or MAIN
        identity = backend.resource_identity(r)
        hint_known = turn_seq is not None and (seq is None or turn_seq < seq)
        candidates = [rec for rec in self.state.get("media_claims", [])
                      if rec.get("profile") == profile and rec.get("chat") == chat_id
                      and rec.get("session") == session_id
                      and rec.get("identity") == identity
                      and self._byte_len_compatible(rec, r)]
        if not candidates:
            return None
        if seq is not None:
            for rec in candidates:                  # exact history occurrence
                if seq in rec.get("seqs", []):
                    return rec
        if hint_known:
            for rec in candidates:                  # same turn anchor
                if rec.get("turn_seq") == turn_seq:
                    return rec
        if seq is not None:
            # History view of a live-claimed file (record has no seq yet), or
            # a second reference in the same turn (record seq after the hint
            # user message), or hint unknown and same path+size: same file.
            # A rebuild after a known user message fails all three.
            for rec in reversed(candidates):
                seqs = rec.get("seqs", [])
                if not seqs and (rec.get("turn_seq") is None
                                 or rec["turn_seq"] < seq):
                    return rec
                if seqs and (not hint_known or max(seqs) > turn_seq):
                    return rec
            return None
        if hint_known:
            # Live view of a file the sweep already claimed by seq: its seq
            # sits after this turn's user message.
            for rec in reversed(candidates):
                if rec.get("turn_seq") is None and rec.get("seqs") \
                        and max(rec["seqs"]) > turn_seq:
                    return rec
        return None

    def _bind_media_record(self, record, seq, r, turn_seq=None):
        changed = False
        if seq is not None and seq not in record.setdefault("seqs", []):
            record["seqs"].append(seq)
            record["seqs"] = record["seqs"][-20:]
            changed = True
        if turn_seq is not None and (seq is None or turn_seq < seq) \
                and record.get("turn_seq") is None:
            record["turn_seq"] = turn_seq
            changed = True
        if record.get("byte_len") is None and r.get("byte_len") is not None:
            record["byte_len"] = r["byte_len"]
            changed = True
        if changed:
            self.save_state()
        return record

    def media_key(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        """Stable key of the claim record for this occurrence (resolving and
        binding aliases), or the key a fresh claim would use."""
        with self.lock:
            record = self._resolve_media_record(chat_id, session_id, seq, r,
                                                profile, turn_seq)
            if record is not None:
                return self._bind_media_record(record, seq, r, turn_seq)["key"]
            anchor = f"s{seq}" if seq is not None else f"t{turn_seq or 0}"
            return (f"v2|{profile or self.profile}|{chat_id}|{session_id or MAIN}|"
                    f"{anchor}|{backend.resource_identity(r)}")

    def media_claimed(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        """Whether any path already claimed this occurrence (pending or sent)."""
        with self.lock:
            return self._resolve_media_record(chat_id, session_id, seq, r,
                                              profile, turn_seq) is not None

    def media_sent(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        with self.lock:
            record = self._resolve_media_record(chat_id, session_id, seq, r,
                                                profile, turn_seq)
            if record is None:
                return False
            self._bind_media_record(record, seq, r, turn_seq)
            return record["key"] not in self._pending_media

    def claim_media_failure_notice(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        key = self.media_key(chat_id, session_id, seq, r, profile, turn_seq)
        cutoff = self.clock() - SENT_LEDGER_RETENTION
        with self.lock:
            notices = self.state.setdefault("media_failures", {})
            for old_key, sent_at in list(notices.items()):
                if float(sent_at) < cutoff:
                    del notices[old_key]
            if key in notices:
                return False
            notices[key] = self.clock()
            self.save_state()
            return True

    def clear_media_failure_notice(self, chat_id, session_id, seq, r, profile=None,
                                  turn_seq=None):
        key = self.media_key(chat_id, session_id, seq, r, profile, turn_seq)
        with self.lock:
            notices = self.state.setdefault("media_failures", {})
            if key in notices:
                del notices[key]
                self.save_state()

    def claim_media(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        """True once per file occurrence: whoever claims it sends it.

        The claim is persisted (record + sent_media + ledger chunk) before
        any download/upload, so a crash or a later sweep with a different
        history window cannot claim it again.
        """
        with self.lock:
            record = self._resolve_media_record(chat_id, session_id, seq, r,
                                                profile, turn_seq)
            if record is not None:
                self._bind_media_record(record, seq, r, turn_seq)
                if seq is not None:
                    self.mark_ledger_sent(
                        session_id, seq, chat_id=chat_id, profile=profile,
                        chunk=f"media:{record['identity']}", complete=False)
                return False
            key = self.media_key(chat_id, session_id, seq, r, profile, turn_seq)
            record = {"key": key, "profile": profile or self.profile,
                      "chat": chat_id, "session": session_id or MAIN,
                      "identity": backend.resource_identity(r),
                      "seqs": [seq] if seq is not None else [],
                      "turn_seq": turn_seq if (turn_seq is not None
                                               and (seq is None or turn_seq < seq)) else None,
                      "byte_len": r.get("byte_len"), "state": "pending",
                      "claimed_at": self.clock()}
            records = self.state.setdefault("media_claims", [])
            records.append(record)
            del records[:-500]
            sent = self.state.setdefault("sent_media", [])
            sent.append(key)
            del sent[:-500]
            self._pending_media.add(key)
            self.save_state()
            if seq is not None:
                self.mark_ledger_sent(session_id, seq, chat_id=chat_id,
                                      profile=profile,
                                      chunk=f"media:{record['identity']}",
                                      complete=False)
        return True

    def release_media(self, chat_id, session_id, seq, r, profile=None, turn_seq=None):
        """Undo a claim whose delivery definitely did not happen (download
        failure, or Telegram explicitly rejected the upload with a 4xx), so
        another path can retry it. Uncertain outcomes must NOT release:
        Telegram may already have the file, and releasing is what made the
        sweep resend it every 45 seconds."""
        with self.lock:
            record = self._resolve_media_record(chat_id, session_id, seq, r,
                                                profile, turn_seq)
            if record is None:
                return
            self._pending_media.discard(record["key"])
            self.state["media_claims"] = [
                rec for rec in self.state.get("media_claims", [])
                if rec.get("key") != record["key"]]
            sent = self.state.setdefault("sent_media", [])
            if record["key"] in sent:
                sent.remove(record["key"])
            self.save_state()

    def complete_media(self, chat_id, session_id, seq, r, profile=None, turn_seq=None,
                       uncertain=False):
        """Mark a claim delivered (or possibly delivered, when UNCERTAIN:
        upload timed out / connection dropped after Telegram may have
        received it). Either way it is never auto-resent."""
        with self.lock:
            record = self._resolve_media_record(chat_id, session_id, seq, r,
                                                profile, turn_seq)
            if record is None:
                return
            self._bind_media_record(record, seq, r, turn_seq)
            self._pending_media.discard(record["key"])
            record["state"] = "uncertain" if uncertain else "sent"
            self.save_state()
            if seq is not None:
                self.mark_ledger_sent(session_id, seq, chat_id=chat_id,
                                      profile=profile,
                                      chunk=f"media:{record['identity']}",
                                      complete=False)

    def prefetch(self, r, muse=None):
        """Start downloading R now (concurrently); returns a future of its bytes."""
        from concurrent.futures import Future
        if self.sync or (r.get("byte_len") or 0) > UPLOAD_LIMIT:
            f = Future()
            f.set_result(None)
            return f
        return self.media_pool.submit(self._timed_download, r, muse)

    def _queue_media_job(self, chat_id, fn, thread_id=_CURRENT_ROUTE):
        """Run media jobs FIFO per chat without holding up text delivery."""
        thread_id = self.effective_thread_id(chat_id, thread_id)
        route_key = self.route_key(chat_id, thread_id)
        if self.sync:
            with self.route_context(chat_id, thread_id):
                return fn()
        with self.lock:
            queue = self.media_send_queues.setdefault(route_key, collections.deque())
            queue.append(fn)
            if route_key in self.media_send_active:
                return None
            self.media_send_active.add(route_key)
        try:
            self.media_send_pool.submit(self._drain_media_jobs, route_key)
        except Exception:
            with self.lock:
                self.media_send_active.discard(route_key)
            raise

    def _drain_media_jobs(self, route_key):
        chat_id, thread_id = route_key if isinstance(route_key, tuple) else (route_key, None)
        while True:
            with self.lock:
                queue = self.media_send_queues.get(route_key)
                if not queue:
                    self.media_send_queues.pop(route_key, None)
                    self.media_send_active.discard(route_key)
                    return
                job = queue.popleft()
            if not self._chat_is_allowed(chat_id):
                log.info("dropping queued media for revoked chat=%s", chat_id)
                continue
            try:
                with self.route_context(chat_id, thread_id):
                    job()
            except Exception as e:  # noqa: BLE001 - a failed file must not stop later jobs
                log.warning("media worker failed chat=%s: %s", chat_id, e)

    def _queue_send_media(self, chat_id, session_id, seq, resource, *, on_complete=None,
                          **kwargs):
        kwargs.setdefault("thread_id", self.current_thread_id(chat_id))
        def send():
            self.send_media(chat_id, session_id, seq, resource, **kwargs)
            if on_complete and self.media_sent(
                    chat_id, session_id, seq, resource, kwargs.get("profile"),
                    kwargs.get("turn_seq")):
                on_complete()
        return self._queue_media_job(chat_id, send, kwargs.get("thread_id"))

    def _timed_download(self, r, muse=None):
        t0 = time.monotonic()
        data = (muse or self.muse).download(r)
        return data, time.monotonic() - t0

    def send_media(self, chat_id, session_id, seq, r, prefix="", fetched=None, claimed=False,
                   turn_seq=None,
                   muse=None, profile=None, thread_id=_CURRENT_ROUTE):
        """Download one file Muse showed and send it (photo/video/audio/document),
        full size, as Muse stored it. Each (chat, session, turn, path) is sent once,
        whichever path (live turn, end of turn, background monitor) gets there
        first. FETCHED: a prefetch() future. A failure becomes a short notice."""
        thread_id = self.effective_thread_id(chat_id, thread_id)
        if not self._chat_is_allowed(chat_id):
            if claimed:
                self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
            return False
        if not claimed and not self.claim_media(chat_id, session_id, seq, r, profile, turn_seq):
            return False
        claimed = True
        name, label = media_name(r), media_label(r)
        caption = (prefix + label).strip() or None
        what = label or name
        if (r.get("byte_len") or 0) > UPLOAD_LIMIT:
            if not self._chat_is_allowed(chat_id):
                self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
                return False
            try:
                self.send(chat_id, f"📎 {esc(prefix)}<b>{esc(what)}</b> 的大小为 {r['byte_len'] // (1024 * 1024)} MB，"
                                   f"超过 Telegram 的大小限制，可用 <code>muse-cli download</code> 下载。")
            except Exception:
                self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
                raise
            self.complete_media(chat_id, session_id, seq, r, profile, turn_seq)
            return True
        t0 = time.monotonic()
        try:
            got = fetched.result(timeout=MEDIA_FETCH_WAIT) if fetched is not None else None
            data, dl = got if got else self._timed_download(r, muse)
        except Exception as e:  # noqa: BLE001
            log.warning("media download failed seq=%s %s: %s", seq, name, str(e)[:200])
            self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
            if self._chat_is_allowed(chat_id) and self.claim_media_failure_notice(
                    chat_id, session_id, seq, r, profile, turn_seq):
                self.send(chat_id, f"📎 {esc(prefix)}无法下载 Muse 提供的 <b>{esc(what)}</b>"
                                   f"（{esc(type(e).__name__)}）。可用 /files 重试。")
            return True
        expected = r.get("byte_len")
        try:
            length_mismatch = expected is not None and len(data) != int(expected)
        except (TypeError, ValueError):
            length_mismatch = True
        if length_mismatch:
            self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
            if self._chat_is_allowed(chat_id) and self.claim_media_failure_notice(
                    chat_id, session_id, seq, r, profile, turn_seq):
                self.send(chat_id, f"📎 {esc(prefix)}下载的 <b>{esc(what)}</b> 不完整："
                                   f"收到 {len(data)} 字节，预期 {esc(expected)} 字节。请重试或用 /files 下载。")
            return True
        t2 = time.monotonic()
        if not self._chat_is_allowed(chat_id):
            self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
            return False
        try:
            self.send_doc(chat_id, name, data, caption=caption, mime=r.get("mime"),
                          thread_id=thread_id)
            self.complete_media(chat_id, session_id, seq, r, profile, turn_seq)
            self.clear_media_failure_notice(chat_id, session_id, seq, r, profile, turn_seq)
            log.info("media sent chat=%s seq=%s kind=%s bytes=%d download=%.2f wait=%.2f upload=%.2f",
                     chat_id, seq, file_kind(name, r.get("mime"), len(data)), len(data),
                     dl, t2 - t0, time.monotonic() - t2)
        except Exception as e:  # noqa: BLE001
            log.warning("media send failed seq=%s %s: %s", seq, name, str(e)[:200])
            # Only an explicit Telegram 4xx rejection (except timeout /
            # conflict) proves the file was NOT delivered; releasing then
            # lets a later sweep retry. A timeout, dropped connection or
            # 5xx may mean Telegram already has it -- releasing there made
            # the sweep resend the same file every 45 seconds. Keep the
            # claim, mark it uncertain, and tell the user once.
            definite = (isinstance(e, TelegramError) and 400 <= e.code < 500
                        and e.code not in (408, 409))
            if definite:
                self.release_media(chat_id, session_id, seq, r, profile, turn_seq)
                notice = (f"📎 {esc(prefix)}无法将 <b>{esc(what)}</b> 发送到 Telegram"
                          f"（{esc(str(e)[:150])}）。")
            else:
                self.complete_media(chat_id, session_id, seq, r, profile, turn_seq,
                                    uncertain=True)
                notice = (f"📎 {esc(prefix)}<b>{esc(what)}</b> 发送结果不确定"
                          f"（{esc(str(e)[:150])}），可能已经送达，为避免重复发送"
                          f"不会自动重试；如未收到可用 /files 手动下载。")
            if self._chat_is_allowed(chat_id) and self.claim_media_failure_notice(
                    chat_id, session_id, seq, r, profile, turn_seq):
                self.send(chat_id, notice)
        return True

    # -- media shown during a turn: sent the moment it appears ---------------------
    def live_media(self, turn, ev):
        """A delta.presentation arrived (subscription thread): start the download
        now and queue the send on its chat's media worker, preserving file order."""
        for r in backend.event_resources(ev):
            identity = backend.resource_identity(r)
            with turn.lock:
                if identity in turn.live_seen:
                    continue
                turn.live_seen.add(identity)
            event_seq = _payload(ev).get("chat_event_seq")
            if not self.claim_media(turn.chat_id, turn.session_id, None, r, turn.profile,
                                    turn_seq=self.media_turn_of(turn.session_id, event_seq,
                                                                turn.user_seq)):
                continue
            turn.timing.mark("media_claimed")
            fut = self.prefetch(r, turn.muse)
            seq = _payload(ev).get("chat_event_seq")
            self._queue_media_job(turn.chat_id,
                                  lambda turn=turn, r=r, fut=fut, seq=seq:
                                  self._send_live(turn, r, fut, seq), turn.thread_id)

    def _send_live(self, turn, r, fut, seq=None):
        """A file Muse showed mid-turn: send it now as its own message.

        The status is dropped, the file goes out, and the status is recreated
        underneath it."""
        chat_id = turn.chat_id
        if not self._chat_is_allowed(chat_id):
            return
        if fut is not None and not self.sync:
            try:
                fut.result(timeout=MEDIA_FETCH_WAIT)  # bytes first, then the chat
            except Exception:     # noqa: BLE001 - send_media reports it
                pass
        delivery_lock = self._delivery_lock(chat_id)
        with delivery_lock:
            if self._chat_is_allowed(chat_id) and self.status_owner(turn):
                self.status_drop(chat_id, "⬆️")
        try:
            self.send_media(chat_id, turn.session_id, seq, r, fetched=fut, claimed=True,
                            muse=turn.muse, profile=turn.profile,
                            turn_seq=self.media_turn_of(turn.session_id, seq,
                                                        turn.user_seq))
            turn.timing.mark("media_sent")
        finally:
            with delivery_lock:
                newest = self.newest_turn(chat_id)
                if (self._chat_is_allowed(chat_id) and not turn.finished
                        and newest in (None, turn)):
                    self.status_create(turn)

    def send_doc_or_text(self, chat_id, name, text, caption=None, markup=None, html="md",
                         _ledger=None):
        try:
            result = self.send_doc(chat_id, name, text.encode(), caption=caption, markup=markup)
            if _ledger:
                self.mark_ledger_sent(_ledger["session_id"], _ledger["seq"], chat_id=chat_id,
                                      profile=_ledger["profile"], complete=True)
            return result
        except Exception as e:  # noqa: BLE001 - preserve a long reply if Telegram rejects the file
            log.warning("long reply document send failed chat=%s name=%s: %s",
                        chat_id, name, str(e)[:200])
        try:
            if html == "md":
                return self.send_md(chat_id, text, markup, _ledger=_ledger)
            return self.send(chat_id, text, markup, html=html, _ledger=_ledger)
        except Exception:  # noqa: BLE001
            log.exception("long reply text fallback failed chat=%s", chat_id)
            try:
                self.send(chat_id, "⚠️ 长回复附件发送失败，分段发送完整文本也失败了。请稍后重试。",
                          html=False)
            except Exception:  # noqa: BLE001
                log.exception("long reply failure notice failed chat=%s", chat_id)
            raise

    def reply_long(self, chat_id, text, stem="output", pre=False, markup=None):
        """Short output as a message (<pre> when pre), long output as a file."""
        if len(text) > CHUNK:
            name = stem if "." in stem else stem + ".txt"
            self.send_doc_or_text(chat_id, name, text,
                                  caption=f"{name}（{len(text)} 个字符）", markup=markup,
                                  html=False)
        elif pre:
            self.send(chat_id, f"<pre>{esc(text)}</pre>", markup)
        else:
            self.send_md(chat_id, text, markup)

    def cb(self, action, *args):
        """Register a button action; returns its callback_data (<= 64 bytes)."""
        token = secrets.token_urlsafe(6)
        with self.lock:
            self.callbacks[token] = (action, args)
            while len(self.callbacks) > 3000:
                self.callbacks.popitem(last=False)
        return "c:" + token

    # -- notifications ----------------------------------------------------------
    def notify(self, text, markup=None, silent=False, html=True):
        if not self.owner:
            return False
        try:
            self.send(self.owner, text, markup, html=html, silent=silent)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("notify failed: %s", e)
            return False

    def auth_problem(self, err):
        with self.lock:
            if (self.state.get("auth_broken") or self._auth_notice_timer is not None
                    or self._auth_notice_sending is not None):
                return
            log.warning("muse.ai auth failed: %s", err)
            self._auth_notice_generation += 1
            generation = self._auth_notice_generation
            if self.auth_notice_delay <= 0:
                timer = None
            else:
                timer = threading.Timer(self.auth_notice_delay,
                                        self._auth_notice_timer_fired, args=(generation,))
                timer.daemon = True
                self._auth_notice_timer = timer
                timer.start()
        if timer is None:
            self._auth_notice_timer_fired(generation)

    def _auth_notice_timer_fired(self, generation):
        with self.lock:
            if (generation != self._auth_notice_generation or self.state.get("auth_broken")
                    or self._auth_notice_sending is not None):
                return
            self._auth_notice_timer = None
            self._auth_notice_sending = generation
            self._auth_recovered_during_notice = False
            text = (
                "🔑 <b>muse.ai 登录已过期</b>，当前配置为 <code>%s</code>，暂时无法连接 Muse。\n"
                "请在装有 Chrome 的电脑上运行 <code>%s</code> 重新导出 Cookie，然后"
                "在私聊中用 /login 更新，或将文件复制到服务器的 <code>%s</code>。"
                "连接恢复后会通知你。" % (esc(self.profile), esc(backend.cli_cmd("auth export")),
                                        esc(backend.cookies_file())))
        sent = self.notify(text) is not False
        recovery = False
        with self.lock:
            if self._auth_notice_sending != generation:
                return
            self._auth_notice_sending = None
            recovered = self._auth_recovered_during_notice
            self._auth_recovered_during_notice = False
            if sent:
                self.state["auth_broken"] = not recovered
                self.save_state()
                recovery = recovered
        if recovery:
            self.notify("✅ muse.ai 登录已恢复。", silent=True)

    def auth_ok(self):
        with self.lock:
            if self._auth_notice_sending is not None:
                self._auth_recovered_during_notice = True
                return
            timer = self._auth_notice_timer
            if timer is not None:
                self._auth_notice_generation += 1
                self._auth_notice_timer = None
                timer.cancel()
            if not self.state.get("auth_broken"):
                return
            self.state["auth_broken"] = False
            self.save_state()
        self.notify("✅ muse.ai 登录已恢复。", silent=True)

    def _cancel_auth_notice_locked(self):
        self._auth_notice_generation += 1
        timer = self._auth_notice_timer
        self._auth_notice_timer = None
        if timer is not None:
            timer.cancel()
        self._auth_notice_sending = None
        self._auth_recovered_during_notice = False

    def muse_down(self, err, secs):
        """Muse unreachable for a while (not a blip): one notice until it is back."""
        self.notify("⚠️ <b>暂时无法连接 Muse</b>，已持续 %s（%s）。"
                    "正在重连，连接恢复后会通知你。" % (fmt_secs(secs), esc(str(err)[:200])), silent=True)

    def muse_up(self, secs):
        self.notify("✅ 已重新连接 Muse，中断了 %s。" % fmt_secs(secs), silent=True)

    # -- dispatch ---------------------------------------------------------------
    def handle_update(self, u):
        msg = u.get("message")
        cq = u.get("callback_query")
        chat_msg = msg or (cq or {}).get("message") or {}
        chat = chat_msg.get("chat") or {}
        if chat.get("type") != "private":
            log.info("ignored update %s from non-private chat", u.get("update_id"))
            return
        user = (msg or cq or {}).get("from") or {}
        uid = user.get("id")
        if uid is None or int(uid) not in self.allowed:
            log.info("ignored update %s from user %s (not allowed)", u.get("update_id"), uid)
            return
        self.remember_main_chat(chat.get("id"))
        if msg and self.record_topic_service(chat.get("id"), msg):
            return
        if cq:
            return self.on_callback(cq, int(uid))
        if msg:
            return self.on_message(msg, int(uid))

    def background(self, fn, *a):
        route = getattr(self._route_local, "route", None)
        if self.sync:
            if route is None:
                return fn(*a)
            with self.route_context(*route):
                return fn(*a)
        self.pool.submit(self._guard_bound, route, fn, *a)

    def _guard_bound(self, route, fn, *a):
        if route is None:
            return self._guard(fn, *a)
        with self.route_context(*route):
            return self._guard(fn, *a)

    def _guard(self, fn, *a):
        try:
            fn(*a)
        except Exception:  # noqa: BLE001
            log.exception("handler failed")

    def on_message(self, msg, uid):
        chat_id = msg["chat"]["id"]
        thread_id = resolve_private_topic_thread_id(msg, self.state)
        with self.route_context(chat_id, thread_id):
            return self._on_message(msg, uid, thread_id)

    def _on_message(self, msg, uid, thread_id):
        chat_id = msg["chat"]["id"]
        text = msg.get("text") or ""
        head, _, rest = text.partition(" ")
        name = head[1:].split("@", 1)[0].lower() if head.startswith("/") else None
        if name is not None and hasattr(self, "cmd_" + name):
            if name in ("login", "cancel"):
                # Consume these in update order, before the next message can arrive.
                return self.run_command(chat_id, uid, name, rest.strip(), msg)
            return self.background(self.run_command, chat_id, uid, name, rest.strip(), msg)
        if text and msg.get("reply_to_message") and panel.take_reply(self, chat_id, uid, msg):
            return
        if name is not None:
            return self.background(self.run_command, chat_id, uid, name, rest.strip(), msg)
        doc_name = (msg.get("document") or {}).get("file_name") or ""
        cookie_document = "cookie" in doc_name.lower() and doc_name.lower().endswith((".txt", ".json"))
        if cookie_document or looks_like_login(text):
            if uid == chat_id == self.owner:
                with self.lock:
                    pending = self.login_request
                    self.login_request = None
                if pending and pending[0] == self.profile and time.monotonic() < pending[1]:
                    return self.background(self.take_cookies, chat_id, msg, pending[0])
            return self.background(self.send, chat_id, "请先在与机器人的私聊中运行 /login，再发送登录信息。")
        media = self.media_of(msg)
        if msg.get("document") and uid == chat_id == self.owner:
            with self.lock:
                pending = self.login_request
            if pending and time.monotonic() < pending[1]:
                # Older clients accepted arbitrary export filenames. Inspect small
                # documents before forwarding a possible session cookie as an attachment.
                if (media.get("size") or 0) <= 1024 * 1024:
                    return self.background(self.check_login_document, chat_id, msg, media, pending)
        if media:
            return self.background(self.upload_and_send, chat_id, msg, media)
        if msg.get("sticker"):
            return self.background(self.send, chat_id, "暂不支持贴纸。可以发图片、文件或文字给 Muse。")
        if text.strip():
            self.enqueue(chat_id, ("text", text, time.time()))

    def run_command(self, chat_id, uid, name, arg, msg, reply=None):
        fn = getattr(self, "cmd_" + name, None) if re.fullmatch(r"[a-z_]+", name) else None
        if fn is None:
            return self.send(chat_id, f"未知命令 /{esc(name)}。请从左下角菜单打开管理面板。")
        if name in ("raw", "update", "login", "cancel", "profile", "autoapprove", "approvals", "topics") \
                and uid != self.owner:
            return self.send(chat_id, "只有机器人所有者可以使用这个命令。")
        try:
            fn(chat_id, arg, msg=msg, uid=uid, reply=reply)
        except AuthError:
            self.send(chat_id, "🔑 muse.ai 登录已过期，请用 /login 更新 Cookie。")
        except (GatewayError, TimeoutError, ValueError, ConnectionError, TelegramError) as e:
            self.send(chat_id, f"⚠️ {esc(str(e)[:600])}")

    def on_callback(self, cq, uid):
        message = cq.get("message") or {}
        chat_id = message.get("chat", {}).get("id") or uid
        thread_id = resolve_private_topic_thread_id(message, self.state)
        with self.route_context(chat_id, thread_id):
            return self._on_callback(cq, uid, chat_id)

    def _on_callback(self, cq, uid, chat_id):
        if uid not in self.allowed or not self._chat_is_allowed(chat_id):
            log.info("ignored callback from revoked user=%s chat=%s", uid, chat_id)
            return
        data = cq.get("data") or ""
        message = cq.get("message") or {}
        mid = message.get("message_id")
        entry = self.callbacks.get(data[2:]) if data.startswith("c:") else None
        if data.startswith("p:") and data[2:] in panel.PAGES:
            entry = ("panel", (data[2:],))
        owner_only = entry and entry[0] in ("decide", "approve_all", "panel_approval")
        try:
            self.api.call("answerCallbackQuery", callback_query_id=cq["id"],
                          text=("只有机器人所有者可以处理审批。"
                                if owner_only and uid != self.owner else
                                None if entry else "这个按钮已过期，请重新运行命令。"))
        except Exception as e:  # noqa: BLE001
            log.warning("answerCallbackQuery failed: %s", e)
        if not entry or (owner_only and uid != self.owner):
            return
        action, args = entry
        if action == "profile" and uid != self.owner:
            return
        if action in ("panel", "panel_command", "panel_prompt", "panel_stop"):
            args = (uid, *args)
        if action == "panel_command" and args[1] in ("login", "cancel"):
            return self._run_callback(chat_id, mid, action, args)
        self.background(self._run_callback, chat_id, mid, action, args)

    def _run_callback(self, chat_id, mid, action, args):
        if not self._chat_is_allowed(chat_id):
            log.info("ignored callback action=%s for revoked chat=%s", action, chat_id)
            return
        try:
            getattr(self, "cb_" + action)(chat_id, mid, *args)
        except RuntimeError as error:
            self.send(chat_id, str(error), html=False)
        except AuthError:
            self.send(chat_id, "🔑 muse.ai 登录已过期，请用 /login 更新 Cookie。")
        except (GatewayError, TimeoutError, ValueError, ConnectionError, TelegramError) as e:
            self.send(chat_id, f"⚠️ {esc(str(e)[:600])}")

    # -- turns ------------------------------------------------------------------
    def active_turn(self, chat_id, thread_id=_CURRENT_ROUTE):
        route_key = self.route_key(chat_id, self.effective_thread_id(chat_id, thread_id))
        return next((t for t in reversed(self.inflight_turns)
                     if t.route_key == route_key and not t.finished),
                    (self.turns.get(route_key) if self.turns.get(route_key)
                     and not self.turns[route_key].finished else None))

    def enqueue(self, chat_id, job):
        """Capture the target at enqueue time; interjections get their own turn."""
        thread_id = self.current_thread_id(chat_id)
        route_key = self.route_key(chat_id, thread_id)
        if thread_id is not None and job[0] == "text":
            # Topics are folders by default: Telegram creates a new topic
            # for every message from All Messages, so auto-creating a
            # session per topic splits the main conversation sentence by
            # sentence. Only topics branched via /new get their own
            # session; the rest route to Main.
            topic = self._topic_state(chat_id, thread_id)
            if topic is None:
                topic = self._pending_topic(self._topic_marker(chat_id, thread_id))
            try:
                if topic and (topic.get("session_id") or topic.get("side_session_enabled")):
                    self.ensure_topic_session(chat_id, thread_id, job[1])
            except RuntimeError as error:
                return self.send(chat_id, str(error), html=False)
        with self.lock:
            turn = self.active_turn(chat_id)
            profile = self.profile
            cfg = dict(self.muse.config())
            cs = dict(self.chat_state(chat_id))
            if job[0] == "text":
                t_recv = job[2] if len(job) > 2 else None
                bound = ("text", job[1], t_recv, profile, cfg,
                         cs["session_id"], cs["title"])
            elif job[0] == "resume":
                resume_profile, resume_cfg = (job[4], job[5]) if len(job) > 5 else (profile, cfg)
                bound = ("resume", job[1], job[2], job[3], resume_profile, resume_cfg)
            else:
                bound = job
            if job[0] == "text" and turn is not None:
                dispatch = True
                ahead = 0
                start = False
            else:
                dispatch = False
                ahead = len(self.queues[route_key])
                self.queues[route_key].append(bound)
                start = route_key not in self.workers
                if start:
                    self.workers[route_key] = None
        if job[0] == "text":
            # The user spoke again: drop the status now; the turn that owns the
            # answer recreates it at the bottom after its next reply.
            with self._delivery_lock(chat_id, thread_id):
                self.status_drop(chat_id, "⬆️")
        log.info("queue chat=%s thread=%s job=%s ahead=%d turn_active=%s", chat_id, thread_id, job[0], ahead,
                 turn is not None)
        if dispatch:
            # Each turn has its own subscription lease on the multiplexed gateway;
            # never replace the active Turn or serialize an interjection behind it.
            self._start_turn_job(chat_id, bound)
            return
        if job[0] == "text" and ahead:
            # Do not trust local state alone: ask the turn to re-check the
            # server; if Muse is actually idle the turn ends and this message
            # goes out right away without a "Queued" notice.
            self.background(self._queued_notice, chat_id, turn, ahead)
        if not start:
            return
        if self.sync:
            self._drain(route_key)
            return
        t = threading.Thread(target=self._drain, args=(route_key,), daemon=True, name=f"tg-turn-{chat_id}-{thread_id}")
        with self.lock:
            self.workers[route_key] = t
        t.start()

    def _start_turn_job(self, chat_id, job, thread_id=None):
        if thread_id is None:
            thread_id = self.current_thread_id(chat_id)
        def run():
            with self.route_context(chat_id, thread_id):
                try:
                    self._run_job(chat_id, job)
                finally:
                    with self.lock:
                        self.turn_threads.discard(threading.current_thread())

        t = threading.Thread(target=run, daemon=True, name=f"tg-interjection-{chat_id}")
        with self.lock:
            self.turn_threads.add(t)
        t.start()

    def _run_job(self, chat_id, job):
        try:
            if job[0] == "text":
                self.run_turn(chat_id, job[1], *job[2:])
            elif job[0] == "resume":
                self.resume_turn(chat_id, *job[1:])
        except Exception:  # noqa: BLE001
            log.exception("turn failed")

    def _queued_notice(self, chat_id, turn, ahead):
        if turn is not None and not ahead:
            turn.recheck_requested = True
            end = time.monotonic() + QUEUE_RECHECK
            while not turn.finished and time.monotonic() < end:
                time.sleep(0.25)
            if turn.finished:
                log.info("queue chat=%s: previous turn was over on re-check; sending now", chat_id)
                return
            log.info("queue chat=%s: Muse still running after re-check; message queued", chat_id)
        with self.lock:
            route_key = self.route_key(chat_id, self.current_thread_id(chat_id))
            still_queued = bool(self.queues[route_key])
        if still_queued:
            self.send(chat_id, "⏳ 消息已排队。Muse 还在处理上一条消息，可用 /stop 停止任务并清空队列。",
                      silent=True)

    def _drain(self, route_key):
        chat_id, thread_id = route_key if isinstance(route_key, tuple) else (route_key, None)
        with self.route_context(chat_id, thread_id):
            return self._drain_route(route_key)

    def _drain_route(self, route_key):
        while True:
            with self.lock:
                if not self.queues[route_key]:
                    self.workers.pop(route_key, None)
                    return
                job = self.queues[route_key].popleft()
            chat_id = route_key[0] if isinstance(route_key, tuple) else route_key
            log.info("dequeue chat=%s job=%s left=%d", chat_id, job[0], len(self.queues[route_key]))
            self._run_job(chat_id, job)

    def run_turn(self, chat_id, text, t_recv=None, profile=None, cfg=None, session_id=None,
                 title=None, thread_id=None):
        if thread_id is None:
            thread_id = self.current_thread_id(chat_id)
        if cfg is None:
            cs = dict(self.chat_state(chat_id, thread_id))
            profile, cfg = self.profile, dict(self.muse.config())
            session_id, title = cs["session_id"], cs["title"]
        # An interjection sent while Muse is busy may not appear in
        # history until the running turn yields, which can take minutes.
        # Waiting only 30 s for its ack falsely reports it undelivered.
        interjection = self.active_turn(chat_id, thread_id) is not None
        turn = Turn(self, chat_id, session_id, title, thread_id)
        turn.profile, turn.cfg = profile, cfg
        turn.muse = self.turn_muse(profile, cfg)
        turn.auto_approve = self.auto_approve_for(cfg)
        turn.timing = Timing(t_recv)
        turn.timing.mark("dequeued")
        self.register_turn(turn)
        self.start_turn_typing(turn)
        log.info("turn start chat=%s session=%s text=%r", chat_id, turn.session_id or MAIN,
                 short(text))

        def bubble():
            self.status_create(turn, "⏳ 正在发送给 Muse…")
        bubble_t = None
        try:
            # The status bubble goes to Telegram while the message goes to Muse.
            if self.sync:
                bubble()
            else:
                bubble_t = threading.Thread(target=lambda: self._run_in_route(
                    chat_id, thread_id, bubble), daemon=True, name=f"tg-bubble-{chat_id}")
                bubble_t.start()
            cfg = turn.cfg
            gw = turn.muse.connect(cfg)
            turn.timing.mark("connected")
            ticker = None
            if not self.sync and hasattr(gw, "lease"):
                threading.Thread(target=self._early_events, args=(turn, gw), daemon=True,
                                 name=f"tg-early-{chat_id}").start()
            try:
                user_seq, _sid = backend.deliver(gw, cfg, text, turn.session_id,
                                             ack_timeout=TURN_TIMEOUT if interjection else 30,
                                             mark=turn.timing.mark)
                turn.timing.mark("delivered")
                if bubble_t is not None:
                    bubble_t.join(timeout=30)
                log.info("turn delivered chat=%s seq=%s", chat_id, user_seq)
                if user_seq is None:
                    log.warning("turn chat=%s: no delivery ack", chat_id)
                    self._turn_error(turn, "⚠️ Muse 未确认收到消息。"
                                     "请先用 /history 查看记录，再决定是否重发。")
                    return
                turn.user_seq = user_seq
                self.last_user_seq[turn.route_key] = user_seq
                self.remember_user_seq(turn.session_id, user_seq)
                turn.dirty = True
                turn.maybe_edit(force=True)
                if not self.sync:
                    ticker = threading.Thread(target=self._tick_turn, args=(turn, gw), daemon=True)
                    ticker.start()
                self._follow(turn, user_seq, require_running=True)
            finally:
                turn.finished = True
                turn.main_events.set()
                gw.close()
        except AuthError:
            if bubble_t is not None:
                bubble_t.join(timeout=30)    # edit the bubble rather than leave it behind
            self._turn_error(turn, "🔑 muse.ai 登录已过期，请用 /login 更新 Cookie。")
        except Exception as e:  # noqa: BLE001
            log.exception("turn error")
            if bubble_t is not None:
                bubble_t.join(timeout=30)
            self._turn_error(turn, f"⚠️ {type(e).__name__}: {str(e)[:400]}")
        finally:
            self.stop_turn_typing(turn)
            turn.finished = True
            self.unregister_turn(turn)
            turn.timing.mark("done")
            log.info("timing chat=%s %s", chat_id, turn.timing.summary())

    def resume_turn(self, chat_id, session_id, title, after_seq, profile=None, cfg=None,
                    thread_id=None):
        """Keep following a turn after a human decided an approval."""
        if thread_id is None:
            thread_id = self.current_thread_id(chat_id)
        if cfg is None:
            profile, cfg = self.profile, dict(self.muse.config())
        turn = Turn(self, chat_id, session_id, title, thread_id)
        turn.profile, turn.cfg = profile, cfg
        turn.muse = self.turn_muse(profile, cfg)
        turn.auto_approve = self.auto_approve_for(cfg)
        turn.user_seq = after_seq
        self.remember_user_seq(turn.session_id, after_seq)
        self.register_turn(turn)
        self.start_turn_typing(turn)
        log.info("turn resume chat=%s session=%s after_seq=%s", chat_id, session_id or MAIN, after_seq)
        try:
            self.status_create(turn, "⏳ Muse 正在继续处理…")
            self._follow(turn, after_seq, require_running=False)
        except AuthError:
            self._turn_error(turn, "🔑 muse.ai 登录已过期，请用 /login 更新 Cookie。")
        except Exception as e:  # noqa: BLE001
            log.exception("resume error")
            self._turn_error(turn, f"⚠️ {type(e).__name__}: {str(e)[:400]}")
        finally:
            self.stop_turn_typing(turn)
            turn.finished = True
            self.unregister_turn(turn)

    def _turn_error(self, turn, text):
        turn.finish()
        turn.delivering = True
        try:
            delivery_lock = self._delivery_lock(turn.chat_id, turn.thread_id)
            with delivery_lock:
                try:
                    self.status_drop(turn.chat_id, "⬆️", turn.thread_id)
                    self.send(turn.chat_id, text, html=False)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self._cleanup_turn_status(turn)
        finally:
            turn.delivering = False

    def _early_events(self, turn, gw):
        """Subscribe before the message is sent: Muse's status shows while the
        delivery ack is still on its way. Only status lines and files are taken
        from here (text deltas come from the turn's own subscription), and it
        ends as soon as that subscription delivers its first record."""
        from ..wait import in_scope

        def on_record(line):
            if turn.main_events.is_set():
                return True
            try:
                ev = json.loads(line)
            except (ValueError, TypeError):
                return False
            if in_scope(ev, turn.session_id) and event_name(ev) in ("agent.status", "delta.presentation"):
                turn.on_event(line)
            return turn.main_events.is_set()
        body = {"capabilities": ["chat_cancel", "delta_stream"]}
        if turn.session_id:
            body["session_id"] = turn.session_id
        try:
            gw.subscribe_raw("chat.subscribe", body=body, max_records=10**6, idle_timeout=TURN_TIMEOUT,
                             overall_timeout=120, on_record=on_record,
                             should_stop=lambda: turn.main_events.is_set() or turn.finished)
        except Exception as e:  # noqa: BLE001
            log.warning("early events subscription failed: %s", e)

    def _tick_turn(self, turn, gw):
        with self.route_context(turn.chat_id, turn.thread_id):
            return self._tick_turn_bound(turn, gw)

    def _tick_turn_bound(self, turn, gw):
        """Flush throttled edits; poll history when no live deltas arrive.
        Uses the sending connection, which nothing else reads during the turn."""
        last_poll = 0.0
        while not turn.finished:
            time.sleep(PREVIEW_TICK_INTERVAL)
            monotonic_now = time.monotonic()
            if (turn.user_seq and monotonic_now - turn.last_delta > POLL_FALLBACK
                    and monotonic_now - last_poll > POLL_FALLBACK):
                last_poll = monotonic_now
                try:
                    body = {"limit": 10}
                    if turn.session_id:
                        body["session_id"] = turn.session_id
                    evs = sorted(gw.call_json("chat.history", body=body).get("chat_events", []),
                                 key=lambda e: e.get("seq") or 0)
                    turn.set_partial_from_history(evs)
                    self.deliver_completed(turn, evs)
                except Exception as e:  # noqa: BLE001
                    log.warning("history poll failed: %s", e)
            if not turn.finished:
                turn.dirty = True       # keep elapsed seconds moving, including after media
                turn.maybe_edit()

    def _follow(self, turn, after_seq, require_running):
        cfg = turn.cfg

        def on_event(line):
            turn.main_events.set()
            turn.on_event(line)
        _code, res = backend.run_wait(
            cfg, turn.session_id, after_seq, TURN_TIMEOUT, require_running=require_running,
            on_event=on_event, auto_approve=turn.auto_approve, connector=turn.muse.connect,
            approver=lambda items: self.approve_forever(items, muse=turn.muse),
            auto_allow_once=self.auto_allow_once,
            should_stop=turn.should_stop,
            recheck=turn.take_recheck, recheck_after=WATCHDOG, log=log)
        turn.finish()
        turn.timing.mark("turn_end")
        log.info("turn end chat=%s session=%s outcome=%s status=%s secs=%.0f replies=%d%s",
                 turn.chat_id, turn.session_id or MAIN, res.get("outcome"), res.get("status"),
                 self.clock() - turn.started, len(res.get("replies") or []),
                 " (stop requested)" if turn.cancel_requested else "")
        self.finish_turn(turn, res)

    def finish_turn(self, turn, res):
        with self.route_context(turn.chat_id, turn.thread_id):
            return self._finish_turn_routed(turn, res)

    def _finish_turn_routed(self, turn, res):
        """Deliver a finished turn; session_busy stays true throughout."""
        turn.finish()
        turn.delivering = True   # busy while queued on the lock too, not just sending
        try:
            delivery_lock = self._delivery_lock(turn.chat_id, turn.thread_id)
            with delivery_lock:
                try:
                    self.status_drop(turn.chat_id, "⬆️", turn.thread_id)
                    self._finish_turn(turn, res)
                finally:
                    self._cleanup_turn_status(turn)
        finally:
            turn.delivering = False

    def _cleanup_turn_status(self, turn):
        """Delete the chat's status (nobody may keep it) and let the newest live
        turn rebuild it, so a finished turn never leaves a bubble behind."""
        stale = turn.status_msg_id
        drop_current = self.status_owner(turn) is not None
        turn.status_msg_id = None
        if drop_current:
            try:
                self.status_drop(turn.chat_id, "⬆️")
            except Exception as e:  # noqa: BLE001 - reply delivery must not fail here
                log.warning("status bubble cleanup failed chat=%s: %s", turn.chat_id, e)
            stale = None
        if stale is not None and stale not in [s["id"] for s in self.statuses.values()]:
            try:
                self.api.call("deleteMessage", chat_id=turn.chat_id, message_id=stale)
            except Exception:  # noqa: BLE001 - it may already be gone
                pass
        other = self.newest_turn(turn.chat_id, turn.thread_id)
        if other is not None and not other.finished:
            self.status_create(other)

    def _finish_turn(self, turn, res):
        chat_id = turn.chat_id
        outcome = res.get("outcome")
        replies = self._pending_replies(turn, res)
        log.info("deliver replies chat=%s seqs=%s lengths=%s", chat_id,
                 [r.get("seq") for r in replies], [len(r["text"]) for r in replies])
        notes = []
        for entry in list(self.auto_log):
            t, aid, title = entry[0], entry[1], entry[2]
            decision = entry[3] if len(entry) > 3 else FOREVER
            label = "总是允许" if decision == FOREVER else "仅这一次"
            where = " ".join(str(x) for x in entry[4:6] if x)
            if t >= turn.started:
                notes.append(f"✅ 已自动审批（{label}）：{title or aid}" + (f" [{where}]" if where else ""))
        markup = None
        if outcome == "needs_input":
            opts = question_options(res)
            markup = keyboard([[button(lbl, self.cb("answer", val))] for lbl, val in opts])
            notes.append("❓ Muse 需要你回答。可以点选答案，也可以直接发消息。")
        elif outcome == "needs_approval":
            rows = []
            for a in res.get("approvals") or []:
                notes.append(f"🔐 待审批：{a.get('title')}　{a.get('question') or ''}")
                if chat_id == self.owner:
                    args = (turn.session_id, turn.title, turn.user_seq, turn.profile, turn.cfg)
                    rows.append(self.approval_row(a, args))
                self.notified.add(a["approval_id"])
            if rows:
                markup = keyboard(rows)
            elif res.get("approvals"):
                notes.append("⚠️ 请机器人所有者处理待审批请求。")
        elif outcome == "failed":
            notes.append("⏹ 已停止。" if turn.cancel_requested
                         else f"⚠️ Muse 的本轮任务已结束：{status_label(res.get('status'))}")
        elif outcome == "timeout":
            if turn.cancel_requested:
                notes.append("⏹ 已请求停止，Muse 尚未确认。请用 /status 查看状态。")
            elif res.get("note"):
                notes.append(f"⚠️ 等待 Muse 时出现问题：{str(res['note'])[:500]}")
            else:
                notes.append(f"⌛ 任务已运行 {fmt_secs(TURN_TIMEOUT)}，"
                             "收到 Muse 的回复后会转发到这里。")
        for e in res.get("auto_approve_errors") or []:
            notes.append(f"⚠️ 无法自动审批 {e.get('approval_id')}：{e.get('error')}")
        evs = self.turn_history(turn)
        # Cap the watermark at what this turn delivered: the history window
        # may already hold a later turn's events, which the monitor must
        # still forward. The user's own message is the floor.
        upto = max([turn.user_seq or 0]
                   + [r.get("seq") or 0 for r in res.get("replies") or []]
                   + [q for q, _r in media_from_events(evs, turn.user_seq or 0)] or [0])
        if turn.live_order:
            self.finish_split(turn, replies, evs, notes, markup)
            turn.timing.mark("final_edit")
            self.after_turn(turn, evs, upto=upto,
                            delivered_seqs=self._turn_delivered_seqs(turn, replies, evs, upto))
            return
        owner = lambda q: self.media_turn_of(turn.session_id, q, turn.user_seq)
        media = [(q, r) for q, r in media_from_events(evs, turn.user_seq or 0)
                 if not self.media_sent(chat_id, turn.session_id, q, r, turn.profile,
                                        turn_seq=owner(q))]
        if len(media) > MAX_FILES_PER_TURN:
            notes.append(f"📎 还有 {len(media) - MAX_FILES_PER_TURN} 个文件，可用 /files 查看。")
            media = media[:MAX_FILES_PER_TURN]
        stem = f"muse-reply-{turn.user_seq}"
        if not media:
            if replies:
                for i, reply in enumerate(replies):
                    last = i == len(replies) - 1
                    body = reply["text"]
                    if last and notes:
                        body = (body + "\n\n" + "\n".join(notes)).strip()
                    reply_stem = stem if i == 0 else f"{stem}-extra-{i}"
                    ledger = {"profile": turn.profile, "session_id": turn.session_id,
                              "seq": reply.get("seq")} if reply.get("seq") is not None else None
                    self.deliver_reply(chat_id, body,
                                       markup if last else None, stem=reply_stem, _ledger=ledger)
            else:
                # Every reply already went out live: only notes (approvals,
                # questions, stop notices) still need a message of their own.
                full = "\n".join(notes).strip()
                if full:
                    self.deliver_reply(chat_id, full, markup, stem=stem)
        else:
            self.deliver_interleaved(turn, replies, media, notes, markup, stem)
        turn.timing.mark("final_edit")
        self.after_turn(turn, evs, upto=upto,
                        delivered_seqs=self._turn_delivered_seqs(turn, replies, evs, upto))

    def finish_split(self, turn, replies, evs, notes, markup):
        """Deliver unsent replies and late files in Muse's sequence order."""
        chat_id = turn.chat_id
        stem = f"muse-reply-{turn.user_seq}"
        shown = media_from_events(evs, turn.user_seq or 0)
        unsent_media = [(q, resource) for q, resource in shown
                        if not self.media_sent(chat_id, turn.session_id, q, resource,
                                               turn.profile,
                                               turn_seq=self.media_turn_of(turn.session_id, q,
                                                                           turn.user_seq))]
        if len(unsent_media) > MAX_FILES_PER_TURN:
            notes.append(f"📎 还有 {len(unsent_media) - MAX_FILES_PER_TURN} 个文件，可用 /files 查看。")
        late = unsent_media[:MAX_FILES_PER_TURN]
        if replies or late:
            self.deliver_interleaved(turn, replies, late, notes, markup, stem)
            return
        tail = "\n".join(notes) or ("⬆️" if markup else "")
        if tail:
            self.send_md(chat_id, tail, markup)

    # -- the chat's single status bubble ------------------------------------------
    def _delivery_lock(self, chat_id, thread_id=_CURRENT_ROUTE):
        route_key = self.route_key(chat_id, self.effective_thread_id(chat_id, thread_id))
        with self.lock:
            return self.delivery_locks.setdefault(route_key, threading.RLock())

    def status_owner(self, turn):
        """The status entry of TURN's chat, only if TURN owns it."""
        with self.lock:
            cur = self.statuses.get(turn.route_key)
        return cur if cur and cur.get("turn") is turn else None

    def newest_turn(self, chat_id, thread_id=_CURRENT_ROUTE):
        """The live turn that owns the chat's status bubble (the last one)."""
        route_key = self.route_key(chat_id, self.effective_thread_id(chat_id, thread_id))
        with self.lock:
            turns = [t for t in self.inflight_turns
                     if t.route_key == route_key and not t.finished]
        return turns[-1] if turns else None

    def status_create(self, turn, text=None):
        """Send the chat's status bubble, so it is the last message again.

        Whatever status the chat had is deleted first: a second turn must never
        leave the previous bubble orphaned in the chat."""
        if turn.finished:
            return None
        self.status_drop(turn.chat_id, "⬆️", turn.thread_id)
        text = text or turn.render_status()
        try:
            mid = self.api.call("sendMessage", chat_id=turn.chat_id, text=text,
                                reply_markup=self.turn_stop_markup(turn),
                                **_thread_params(turn.thread_id))["message_id"]
        except Exception as e:  # noqa: BLE001 - a missing status must not break the turn
            log.warning("status bubble failed chat=%s: %s", turn.chat_id, e)
            return None
        with self.lock:
            self.statuses[turn.route_key] = {"id": mid, "text": text, "turn": turn}
            saved = self.state.setdefault("status_msgs", {})
            saved[self.status_key(turn.chat_id, turn.thread_id)] = mid
            self.save_state()
        turn.status_msg_id = mid
        turn.status_shown = text
        turn.timing.mark("bubble_sent")
        return mid

    def turn_stop_markup(self, turn):
        if turn.stop_callback_data is None:
            turn.stop_callback_data = self.cb("stop", turn.started)
        return keyboard([[button("⏹ 停止", turn.stop_callback_data)]])

    def _send_typing(self, turn):
        if not self._chat_is_allowed(turn.chat_id):
            return
        try:
            send_action = getattr(self.api, "send_chat_action", None)
            if send_action:
                send_action(turn.chat_id, "typing", message_thread_id=turn.thread_id)
            else:
                self.api.call("sendChatAction", chat_id=turn.chat_id, action="typing",
                              **_thread_params(turn.thread_id))
        except Exception as error:  # noqa: BLE001 - typing is optional decoration
            log.debug("typing action failed chat=%s: %s", turn.chat_id, error)

    def start_turn_typing(self, turn):
        self._send_typing(turn)
        if self.sync:
            return

        def refresh():
            while not turn.finished and not turn.typing_stop.wait(TYPING_REFRESH):
                if turn.finished:
                    return
                self._send_typing(turn)

        turn.typing_thread = threading.Thread(target=refresh, daemon=True,
                                              name=f"tg-typing-{turn.chat_id}-{turn.thread_id}")
        turn.typing_thread.start()

    @staticmethod
    def stop_turn_typing(turn):
        turn.typing_stop.set()
        if turn.typing_thread and turn.typing_thread is not threading.current_thread():
            turn.typing_thread.join(timeout=0.2)

    @staticmethod
    def status_key(chat_id, thread_id=None):
        return str(chat_id) if thread_id is None else f"{chat_id}:{thread_id}"

    def status_drop(self, chat_id, fallback=None, thread_id=_CURRENT_ROUTE):
        """Delete the chat's status bubble (interjection, or before a reply)."""
        thread_id = self.effective_thread_id(chat_id, thread_id)
        route_key = self.route_key(chat_id, thread_id)
        with self.lock:
            cur = self.statuses.pop(route_key, None)
            if cur and cur["turn"].status_msg_id == cur["id"]:
                cur["turn"].status_msg_id = None
            saved = self.state.get("status_msgs") or {}
            status_key = self.status_key(chat_id, thread_id)
            if status_key in saved:
                saved.pop(status_key, None)
                self.save_state()
        if cur is None:
            return
        try:
            self.api.call("deleteMessage", chat_id=chat_id, message_id=cur["id"])
        except Exception as e:  # noqa: BLE001 - keep the chat usable when Telegram refuses
            log.warning("status delete failed chat=%s: %s", chat_id, e)
            if fallback:
                try:
                    self.edit(chat_id, cur["id"], fallback, html=False)
                except Exception:  # noqa: BLE001
                    log.warning("status fallback edit failed chat=%s", chat_id)

    def status_refresh(self, turn):
        """Delete the status and recreate it: the status stays the last message."""
        with self.lock:
            has_status = turn.route_key in self.statuses
        if has_status:
            self.status_drop(turn.chat_id, "⬆️", turn.thread_id)
        if not turn.finished:
            self.status_create(turn)

    def send_live_reply(self, turn, key, text, payload=None):
        """A Muse message finished: send it as its own permanent Telegram message.

        The status bubble is deleted first and recreated afterwards, so replies
        always land above it and the status keeps sitting at the bottom."""
        from ..wait import clean_text
        text = clean_text(text)
        if turn.finished or not (text or "").strip():
            return
        with turn.lock:
            if key in turn.live_sent_keys:
                return
            turn.live_sent_keys.add(key)
            turn.live_texts.append(text.strip())
        seq = None
        if payload is not None:
            # Only the chat event sequence is a ledger key; a delta's
            # message_seq names the message, not its place in the chat.
            value = payload.get("chat_event_seq")
            if isinstance(value, int):
                seq = value
        ledger = ({"profile": turn.profile, "session_id": turn.session_id, "seq": seq}
                  if seq is not None else None)
        with self.lock:
            delivery_lock = self.delivery_locks.setdefault(turn.route_key, threading.Lock())
        with delivery_lock:
            with self.lock:
                has_status = turn.route_key in self.statuses
            if has_status:
                self.status_drop(turn.chat_id, "⬆️", turn.thread_id)
            try:
                if needs_document(text):
                    self.send_doc_or_text(turn.chat_id, doc_name(f"muse-reply-{seq or 0}", text), text,
                                          caption="Muse 的完整回复", _ledger=ledger)
                else:
                    self.send_md(turn.chat_id, text, None, _ledger=ledger)
            except Exception as e:  # noqa: BLE001 - the turn-end sweep retries this reply
                log.warning("live reply send failed chat=%s seq=%s: %s", turn.chat_id, seq, e)
                with turn.lock:
                    turn.live_sent_keys.discard(key)
                    if turn.live_texts and turn.live_texts[-1] == text.strip():
                        turn.live_texts.pop()
            newest = self.newest_turn(turn.chat_id, turn.thread_id)
            if newest is not None and not newest.finished:
                self.status_create(newest)

    def deliver_completed(self, turn, evs):
        """Send the replies of EVS that are finished and not delivered yet.

        Muse's live stream only carries text deltas: a reply becomes final in
        history (`status: completed`) and nothing announces it, so the ticker
        polls history every few seconds and this turns those into messages."""
        floor = turn.user_seq or 0
        sent = 0
        for e in sorted(evs, key=lambda e: e.get("seq") or 0):
            if e.get("event_name") != "message.assistant":
                continue
            seq = e.get("seq") or 0
            if seq <= floor:
                continue
            payload = _payload(e)
            status = str(payload.get("status") or e.get("status") or "").lower()
            if status not in ("completed", "done", "finished"):
                continue
            text = ev_text(e)
            if not (text or "").strip():
                continue
            if self.ledger_sent(turn.session_id, seq, chat_id=turn.chat_id, profile=turn.profile):
                continue
            with turn.lock:
                if text.strip() in turn.live_texts:
                    continue
            self.send_live_reply(turn, f"seq:{seq}", text, {"chat_event_seq": seq})
            sent += 1
        if sent:
            log.info("live replies sent chat=%s count=%d", turn.chat_id, sent)

    def _pending_replies(self, turn, res=None):
        """Replies of this turn Telegram has not received yet.

        The wait result is a snapshot taken when the wait returned, so a reply
        that lands as the turn ends (a long task's final summary arriving after
        an interjection) is otherwise lost. Re-read history, keep what the
        ledger says was never sent, and skip what this turn already sent live."""
        out = []
        live = []
        with turn.lock:
            live = list(turn.live_texts)
        try:
            evs = self.turn_history(turn)
        except Exception as e:  # noqa: BLE001
            log.warning("pending replies: history failed chat=%s: %s", turn.chat_id, e)
            evs = []
        floor = turn.user_seq or 0
        for e in sorted(evs, key=lambda e: e.get("seq") or 0):
            if e.get("event_name") != "message.assistant":
                continue
            seq = e.get("seq") or 0
            if seq <= floor:
                continue
            text = ev_text(e)
            if not (text or "").strip():
                continue
            if self.ledger_sent(turn.session_id, seq, chat_id=turn.chat_id, profile=turn.profile):
                continue
            if text.strip() in live:
                live.remove(text.strip())
                with turn.lock:
                    turn.live_matched.append(seq)
                continue
            out.append({"seq": seq, "text": text})
        if out:
            return out
        for reply in _delivery_replies((res or {}).get("replies")):
            if reply.get("seq") is not None and self.ledger_sent(
                    turn.session_id, reply["seq"], chat_id=turn.chat_id, profile=turn.profile):
                continue
            if reply["text"].strip() in live:
                live.remove(reply["text"].strip())
                continue
            out.append(reply)
        return out

    def turn_history(self, turn):
        try:
            return (getattr(turn, "muse", self.muse)).history(turn.session_id, 40)
        except Exception as e:  # noqa: BLE001
            log.warning("turn history failed: %s", e)
            return []

    def _unsent_replies(self, turn, replies):
        return [reply for reply in _delivery_replies(replies)
                if reply.get("seq") is None or not self.ledger_sent(
                    turn.session_id, reply["seq"], chat_id=turn.chat_id,
                    profile=turn.profile)]

    def deliver_interleaved(self, turn, replies, media, notes, markup, stem, reply_offset=0):
        """Deliver text replies and media in Muse's event order."""
        chat_id = turn.chat_id
        replies = self._unsent_replies(turn, replies)
        items = sorted([(r.get("seq") or 0, 0, "text", r["text"]) for r in replies]
                       + [(q, 1, "media", r) for q, r in media], key=lambda x: (x[0], x[1]))
        segs = []
        for seq, _o, kind, val in items:
            segs.append((kind, seq, val))
        tail = "\n".join(notes)

        def put(t, mk=None, reply_stem=stem, seq=None):
            ledger = ({"profile": turn.profile, "session_id": turn.session_id, "seq": seq}
                      if seq is not None else None)
            self.deliver_reply(chat_id, t, mk, stem=reply_stem, _ledger=ledger)

        reply_count = reply_offset
        for i, (kind, seq, val) in enumerate(segs):
            last = i == len(segs) - 1
            if kind == "text":
                reply_count += 1
                reply_stem = stem if reply_count == 1 else f"{stem}-extra-{reply_count - 1}"
                put((val + ("\n\n" + tail if last and tail else "")).strip(),
                    markup if last else None, reply_stem, seq)
                continue
            q, r = seq, val
            turn_seq = self.media_turn_of(turn.session_id, q, turn.user_seq)
            self._queue_send_media(
                chat_id, turn.session_id, q, r, muse=turn.muse, profile=turn.profile,
                turn_seq=turn_seq,
                on_complete=lambda q=q, r=r, turn_seq=turn_seq: self.mark_ledger_sent(
                    turn.session_id, q, chat_id=chat_id, profile=turn.profile,
                    complete=True))
            if last and (tail or markup):
                put(tail or "⬆️", markup)

    def deliver_reply(self, chat_id, text, markup=None, stem="muse-reply", _ledger=None):
        if needs_document(text):
            self.send_doc_or_text(chat_id, doc_name(stem, text), text,
                                  caption="Muse 的完整回复", markup=markup, _ledger=_ledger)
        else:
            self.send_md(chat_id, text, markup, _ledger=_ledger)

    def _turn_delivered_seqs(self, turn, replies, evs, upto):
        delivered = {int(reply["seq"]) for reply in replies if reply.get("seq") is not None}
        delivered.update(turn.live_matched)     # sent live, matched back in history
        for seq, resource in media_from_events(evs, turn.user_seq or 0, upto):
            if self.media_sent(turn.chat_id, turn.session_id, seq, resource, turn.profile,
                               turn_seq=self.media_turn_of(turn.session_id, seq,
                                                           turn.user_seq)):
                delivered.add(int(seq))
        return delivered

    def after_turn(self, turn, evs=None, upto=None, delivered_seqs=None):
        """Record only reply/media sequences whose delivery completed."""
        if evs is None:
            evs = self.turn_history(turn)
        if delivered_seqs is None:
            delivered_seqs = [e.get("seq") for e in evs
                              if e.get("event_name") == "message.assistant"
                              and e.get("seq") is not None
                              and (upto is None or (e.get("seq") or 0) <= upto)]
        for seq in delivered_seqs:
            if seq is not None and (upto is None or int(seq) <= upto):
                self.mark_ledger_sent(turn.session_id, seq, chat_id=turn.chat_id,
                                      profile=turn.profile, complete=True)

    def _record_claim(self, claim, aid, decision, title, kind=None, scope=None):
        """Record a successful decide for a claim owned by this call.

        Returns True only if this call owned the claim when it resolved:
        a superseded owner records nothing, discards nothing, and must
        not return the id as done. The decision is recorded before the
        claim's event is set, so a waiter that wakes on the event sees
        the decision in decided_approvals/auto_log."""
        with self.lock:
            if claim.superseded:
                claim.failed = True
                claim.event.set()
                return False
            self.decided_approvals[aid] = decision
            claim.decision = decision
            self.auto_log = self.auto_log[-50:] + [(self.clock(), aid, title, decision, kind, scope)]
            claim.event.set()
            if self._inflight_claims.get(aid) is claim:
                del self._inflight_claims[aid]
            return True

    def _fail_claim(self, claim, aid):
        """Release a claim whose decide failed or produced no decision.

        A superseded owner touches nothing shared: the takeover owner
        owns the claim set and any decision it recorded. A failing
        claim never recorded a decision, so this must never erase
        decided_approvals: only _record_claim writes that dict, and a
        decision recorded by a takeover must survive a later failure
        path for the original claim (for example a second _fail_claim
        during gateway teardown)."""
        with self.lock:
            if claim.superseded:
                claim.failed = True
                claim.event.set()
                return False
            claim.failed = True
            claim.event.set()
            if self._inflight_claims.get(aid) is claim:
                del self._inflight_claims[aid]
            self.claimed.discard(aid)
            return True

    def _await_claim(self, a, claim):
        """Wait bounded for an in-flight claim; return (done, takeover).

        If the owner decided, done is True and takeover is None. If the
        owner failed, resolved without a decision, or did not resolve
        within claim_wait_seconds, takeover is a fresh claim this caller
        owns and must decide itself. If a different claim took over in
        the meantime, wait on that one instead of overwriting it, so
        three concurrent callers cannot each decide the same id. A chain
        of takeovers is followed at most CLAIM_CHAIN_MAX hops: past that
        the waiter takes over anyway (superseding the chain head too, so
        its owner cannot record a decision alongside the takeover),
        bounding the wait at CLAIM_CHAIN_MAX x claim_wait_seconds."""
        aid = a["approval_id"]
        current = claim
        hops = 0
        while True:
            settled = current.event.wait(self.claim_wait_seconds)
            with self.lock:
                if current.decision is not None:
                    return True, None
                nxt = self._inflight_claims.get(aid)
                if nxt is not None and nxt is not current:
                    hops += 1
                    if hops < CLAIM_CHAIN_MAX:
                        current = nxt
                        continue
                    nxt.superseded = True
                    current.superseded = True
                if not settled:
                    current.superseded = True
                if self._inflight_claims.get(aid) is current:
                    del self._inflight_claims[aid]
                self.claimed.add(aid)
                takeover = _InFlightClaim()
                self._inflight_claims[aid] = takeover
                return False, takeover

    # -- approvals ----------------------------------------------------------------
    def approve_forever(self, items, muse=None):
        """Approver for run_wait and the monitor: decide each approval once
        with the shared helper's decision (allow_always when offered, else
        allow_once when the fallback toggle is on). Ids are claimed so two
        threads never decide the same one; a failed decide discards the
        claim so it can be retried. A second caller that finds an id
        already being decided waits, bounded by claim_wait_seconds, for
        that claim to resolve instead of ending its turn as
        needs_approval: if the first thread decided, the second caller
        returns done with the real decision; if it failed or timed out,
        the second caller decides itself. An id claimed without an
        in-flight registry entry (only ever set up directly in tests)
        is still neither returned as done nor re-decided here. The
        no-forever warning fires at most once per id and never blocks a
        later decision."""
        muse = muse or self.muse
        done, todo = [], []
        waited = []
        with self.lock:
            for a in items:
                aid = a["approval_id"]
                if aid in self.decided_approvals:
                    done.append(aid)
                elif aid in self._inflight_claims:
                    waited.append((a, self._inflight_claims[aid]))
                elif aid in self.claimed:
                    pass  # claimed without a registry entry: undecided, not done
                else:
                    claim = _InFlightClaim()
                    self._inflight_claims[aid] = claim
                    self.claimed.add(aid)
                    todo.append((a, claim))
        for a, claim in waited:
            is_done, takeover = self._await_claim(a, claim)
            if is_done:
                done.append(a["approval_id"])
            else:
                todo.append((a, takeover))
        if not todo:
            return done
        try:
            with muse.gw() as g:
                for a, claim in todo:
                    aid = a["approval_id"]
                    try:
                        decision = choose_auto_decision(a, self.auto_approve, self.auto_allow_once)
                        if decision is None:
                            with self.lock:
                                warned = aid in self.warned_no_forever
                                self.warned_no_forever.add(aid)
                            self._fail_claim(claim, aid)
                            if not warned:
                                log.warning("approval %s offers no forever option %s "
                                            "[%s %s] %s", aid, a.get("options"),
                                            a.get("kind"), a.get("scope"), a.get("title"))
                            continue
                        backend.decide_approval(g, aid, decision)
                    except Exception as e:  # noqa: BLE001 - any decide failure must release the claim
                        log.warning("auto-approve %s failed: %s", aid, e)
                        self._fail_claim(claim, aid)
                        continue
                    if self._record_claim(claim, aid, decision, a.get("title"), a.get("kind"),
                                          a.get("scope")):
                        done.append(aid)
                        log.info("auto-approved %s (%s): %s [%s %s]", aid, decision,
                                 a.get("title"), a.get("kind"), a.get("scope"))
        except Exception as e:  # noqa: BLE001 - gw acquisition/close failure: release undecided claims
            log.warning("auto-approve gateway unavailable: %s", e)
            for a, claim in todo:
                if a["approval_id"] not in done:
                    self._fail_claim(claim, a["approval_id"])
        return done

    def on_pending(self, pend, chat_id=None, thread_id=None):
        """Monitor saw pending approvals (from any turn, ours or not)."""
        def notice_key(approval_id):
            if chat_id is None or (chat_id == self.owner and thread_id is None):
                return approval_id
            return approval_id, self.route_key(chat_id, thread_id)

        def send_notice(text, markup=None, silent=False):
            if chat_id is None:
                return self.notify(text, markup, silent=silent)
            return self.send(chat_id, text, markup, silent=silent, thread_id=thread_id)

        described = [describe_approval(a) for a in pend]
        if self.auto_approve:
            # Only ids already decided are skipped here: an in-flight id
            # must reach approve_forever so this caller waits bounded on
            # the shared claim registry and takes over if it fails or
            # times out, exactly like the Waiter path. Filtering on
            # `claimed` would skip it entirely.
            new = [d for d in described if d["approval_id"] not in self.decided_approvals]
            if new:
                self.approve_forever(new)
                if any(not t.finished for t in self.all_turns()):
                    return   # the running turn lists them in its reply
            if not any(not t.finished for t in self.all_turns()):
                decisions = dict(self.decided_approvals)
                # Claim notification slots atomically: concurrent
                # on_pending callers waiting on the same claim must
                # notify a decided id once per delivery route.
                to_notify = []
                with self.lock:
                    for d in described:
                        aid = d["approval_id"]
                        key = notice_key(aid)
                        if aid in self.decided_approvals and key not in self.notified:
                            self.notified.add(key)
                            to_notify.append(d)
                for d in to_notify:
                    label = "总是允许" if decisions.get(d["approval_id"], FOREVER) == FOREVER else "仅这一次"
                    send_notice(f"✅ 已自动审批（{label}）：{esc(d.get('title') or d['approval_id'])}",
                                silent=True)
            # Approvals auto-approve may not decide (no forever option and
            # the allow_once fallback off, or deny-only) would otherwise sit
            # unseen: they get buttons like with auto-approve off.
            described = [d for d in described if d["approval_id"] not in self.decided_approvals
                         and choose_auto_decision(d, True, self.auto_allow_once) is None]
            if not described:
                return
        if any(not t.finished for t in self.all_turns()):
            return   # the running turn shows its own buttons when it stops
        for d in described:
            key = notice_key(d["approval_id"])
            if key in self.notified:
                continue
            self.notified.add(key)
            send_notice(self.approval_text(d), self.approval_markup(d))

    def approval_text(self, d):
        t = f"🔐 <b>{esc(d.get('title') or '待审批')}</b>\n{esc(d.get('question') or '')}"
        if d.get("why"):
            t += f"\n<i>{esc(d['why'])}</i>"
        return t

    def approval_row(self, d, resume=(None, None, None, None, None), from_panel=False):
        """Offer allow_always (or allow_once when unavailable) and deny."""
        from ..wait import ONCE, offers_once
        aid = d["approval_id"]
        row = []
        if offers_forever(d):
            row.append(button("✅ 总是允许", self.cb("decide", aid, FOREVER, *resume, from_panel)))
        elif offers_once(d):
            row.append(button("✅ 仅这一次", self.cb("decide", aid, ONCE, *resume, from_panel)))
        row.append(button("❌ 拒绝", self.cb("decide", aid, "deny", *resume, from_panel)))
        return row

    def approval_markup(self, d, resume=(None, None, None, None, None)):
        return keyboard([self.approval_row(d, resume)])

    def cb_decide(self, chat_id, mid, aid, decision, session_id, title, after_seq,
                  profile=None, cfg=None, from_panel=False):
        muse = self.turn_muse(profile, cfg) if profile is not None and cfg is not None else self.muse
        with muse.gw() as g:
            backend.decide_approval(g, aid, decision)
        label = {FOREVER: "✅ 已设为总是允许", "allow_once": "✅ 已仅允许这一次"}.get(decision, "❌ 已拒绝")
        if from_panel:
            return panel.card(self, chat_id, mid, f"{label}：<code>{esc(aid)}</code>",
                              [[panel.action(self, "🔐 查看待审批", "approvals")]], "home")
        self.send(chat_id, f"{label}：<code>{esc(aid)}</code>", silent=True)
        if mid:
            try:
                self.api.call("editMessageReplyMarkup", chat_id=chat_id, message_id=mid,
                              reply_markup=keyboard([]))
            except Exception:  # noqa: BLE001
                pass
        if after_seq is not None and self.active_turn(chat_id) is None:
            self.enqueue(chat_id, ("resume", session_id, title, after_seq, profile, cfg))

    def cb_approve_all(self, chat_id, mid):
        with self.muse.gw() as g:
            pend = backend.pending_approvals(g)
            done = []
            for a in pend:
                d = describe_approval(a)
                if offers_forever(d):
                    backend.decide_approval(g, d["approval_id"], FOREVER)
                    done.append(d.get("title") or d["approval_id"])
        self.send(chat_id, "✅ 已设为总是允许：" + (esc(", ".join(done)) or "没有待审批请求"))

    def cb_answer(self, chat_id, mid, value):
        if mid:
            try:
                self.api.call("editMessageReplyMarkup", chat_id=chat_id, message_id=mid,
                              reply_markup=keyboard([]))
            except Exception:  # noqa: BLE001
                pass
        self.send(chat_id, f"➡️ {esc(value)}", silent=True)
        self.enqueue(chat_id, ("text", value))

    # -- media in ---------------------------------------------------------------
    @staticmethod
    def media_of(msg):
        if msg.get("photo"):
            ph = msg["photo"][-1]
            return {"file_id": ph["file_id"], "name": f"photo-{msg.get('message_id')}.jpg",
                    "mime": "image/jpeg", "size": ph.get("file_size")}
        for key in ("document", "video", "audio", "voice", "video_note", "animation"):
            m = msg.get(key)
            if m:
                ext = {"voice": ".ogg", "video": ".mp4", "video_note": ".mp4", "audio": ".mp3",
                       "animation": ".mp4"}.get(key, "")
                return {"file_id": m["file_id"],
                        "name": m.get("file_name") or f"{key}-{msg.get('message_id')}{ext}",
                        "mime": m.get("mime_type"), "size": m.get("file_size")}
        return None

    def upload_and_send(self, chat_id, msg, media, data=None):
        if data is None:
            try:
                data, _fp = self.api.download(media["file_id"])
            except (ValueError, TelegramError, ConnectionError) as e:
                return self.send(chat_id, f"⚠️ 无法从 Telegram 下载文件：{esc(str(e))}")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", media["name"]).strip("._") or "file"
        path = f"{INBOX}/{time.strftime('%Y%m%d-%H%M%S')}-{safe}"
        try:
            self.muse.fs(lambda fs: fs.write_file(path, data, overwrite=False))
        except AuthError:
            return self.send(chat_id, "🔑 muse.ai 登录已过期，请用 /login 更新 Cookie。")
        except (GatewayError, TimeoutError) as e:
            return self.send(chat_id, f"⚠️ 上传到系统文件失败：{esc(str(e)[:300])}")
        except Exception as e:  # noqa: BLE001 - never fail silently on the user
            log.exception("upload failed path=%s bytes=%d", path, len(data))
            return self.send(chat_id, f"⚠️ 上传到系统文件失败（{esc(type(e).__name__)}）："
                                      f"{esc(str(e)[:300])}")
        caption = (msg.get("caption") or "").strip()
        note = (f"[Telegram 附件已保存到系统文件：{path}"
                f"（{len(data)} 字节{', ' + media['mime'] if media.get('mime') else ''}）]")
        self.send(chat_id, f"📥 已保存到 <code>{esc(path)}</code>", silent=True)
        self.enqueue(chat_id, ("text", f"{caption}\n\n{note}" if caption
                               else f"我从 Telegram 发来了一个文件。{note}"))

    # -- commands ---------------------------------------------------------------
    def cmd_menu(self, chat_id, arg, uid=None, **_):
        panel.show(self, chat_id, None, "home", uid)

    def cmd_start(self, chat_id, arg, **_):
        self.send(chat_id, "👋 直接发消息即可与 Muse 聊天。需要管理时，请发送 /menu。")

    def cmd_help(self, chat_id, arg, **_):
        self.send(chat_id, "<b>Telegram 上的 Muse</b>\n发文字、照片或文件即可聊天。"
                           "发送 /menu 打开管理面板。")

    def cb_panel(self, chat_id, mid, uid, page):
        panel.show(self, chat_id, mid, page, uid)

    def cb_panel_command(self, chat_id, mid, uid, name, arg, back, target=None):
        if target and target != (self.profile, self.chat_state(chat_id)["session_id"]):
            return panel.show(self, chat_id, mid, "thread", uid)
        panel.run(self, chat_id, mid, uid, name, arg, back)

    def cb_panel_prompt(self, chat_id, mid, uid, key, target):
        panel.prompt(self, chat_id, uid, key, target)

    def cb_panel_stop(self, chat_id, mid, uid, started):
        turn = self.active_turn(chat_id)
        if turn and turn.started == started:
            panel.run(self, chat_id, mid, uid, "stop", "", "home")
        else:
            panel.show(self, chat_id, mid, "home", uid)

    def cb_stop(self, chat_id, mid, started):
        if not self._chat_is_allowed(chat_id):
            return
        turn = self.active_turn(chat_id)
        if turn is None or turn.started != started:
            return self.send(chat_id, "当前任务已结束或已被新任务替代。", silent=True)
        if turn.cancel_requested:
            return
        return self.cmd_stop(chat_id, "")

    def cmd_stop(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        cs = self.chat_state(chat_id)
        route_key = self.route_key(chat_id, self.current_thread_id(chat_id))
        turns = [t for t in self.all_turns() if t.route_key == route_key and not t.finished]
        targets = {(t.profile, t.session_id, t.muse) for t in turns}
        if not targets:
            if cs.get("thread_id") is not None and not cs.get("session_id"):
                return respond(chat_id, "当前侧边话题尚未绑定 Muse 会话，没有可停止的任务。")
            targets = {(self.profile, cs["session_id"], self.muse)}
        cancelled = False
        for _profile, sid, muse in targets:
            with muse.gw() as g:
                result = backend.cancel_turn(g, sid)
            cancelled = cancelled or (bool(result.get("cancelled")) if isinstance(result, dict) else False)
        with self.lock:
            dropped = len(self.queues[route_key])
            self.queues[route_key].clear()
        log.info("stop chat=%s sessions=%s cancelled=%s dropped=%d", chat_id,
                 [sid or MAIN for _profile, sid, _muse in targets], cancelled, dropped)
        for turn in turns:
            turn.cancel_requested = True
            turn.recheck_requested = True
            turn.status = "⏹ 正在停止…"
            turn.dirty = True
            # The turn ends on Muse's cancelled status; stop following it after
            # a grace period anyway so the chat never stays stuck.
            if not self.sync:
                timer = threading.Timer(20, lambda t=turn: setattr(t, "stop_waiting", True))
                timer.daemon = True
                timer.start()
        text = "⏹ 已停止 Muse 的当前任务。" if cancelled else "⏹ 已发送停止请求。Muse 当前没有正在运行的任务。"
        if dropped:
            text += f" 已清空队列中的 {dropped} 条消息。"
        respond(chat_id, text)

    def cmd_status(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        cs = self.chat_state(chat_id)
        with self.muse.gw() as g:
            st = backend.status_data(g)
        if cs.get("thread_id") is not None and not cs.get("session_id"):
            server = "此侧边话题尚未绑定 Muse 会话"
        else:
            try:
                with self.muse.gw() as g:
                    server = backend.task_state(g, cs["session_id"]) or "未知"
            except (GatewayError, TimeoutError, ConnectionError, OSError) as e:
                server = f"未知（{str(e)[:80]}）"
        ident = st.get("identity") if isinstance(st.get("identity"), dict) else {}
        name = ident.get("name") or ident.get("display_name") or ident.get("assistant_name")
        turn = self.active_turn(chat_id)
        settings = self.state.get("topic_settings") or {}
        def capability(field):
            if settings.get(field) is True:
                return "已开启"
            return "未开启" if settings.get(field) is False else "未确认"
        if cs.get("thread_id") is not None:
            here = (f"侧边话题：{esc(cs['title'])}（ID <code>{cs['thread_id']}</code>） · "
                    f"side session <code>{esc(cs.get('session_id') or '尚未创建')}</code>")
        else:
            here = "主对话（General）"
        now = (f"{esc(turn.status)} · {fmt_secs(self.clock() - turn.started)}" if turn
               else "空闲（本聊天暂无任务）")
        lines = [f"<b>Muse</b>{' · ' + esc(name) if name else ''}",
                 f"虚拟机：<code>{esc(st.get('vm_id'))}</code> · 聊天数：{st.get('sessions')}",
                 f"未读：<code>{esc(json.dumps(st.get('unread'), ensure_ascii=False)[:200])}</code>",
                 f"当前聊天：{here}",
                 f"当前状态：{now}",
                 f"Muse 任务（服务端）：<code>{esc(status_label(server))}</code>",
                 f"配置：<code>{esc(self.profile)}</code> · 自动审批："
                 f"{'开启（总是允许）' if self.auto_approve else '关闭'} · 备用选项「仅这一次」："
                 f"{'开启' if self.auto_allow_once else '关闭'} · 进度转发："
                 f"{'开启' if self.state.get('watch') else '关闭'}",
                 f"私聊话题：{capability('enabled')} · 侧边栏：{capability('sidebar')} · "
                 f"用户可建话题：{capability('allows_users_to_create_topics')}",
                 f"muse-cli {esc(__version__)}"]
        if ident.get("tagline") or ident.get("vibe"):
            lines.insert(1, f"<i>{esc(str(ident.get('tagline') or ident.get('vibe'))[:300])}</i>")
        respond(chat_id, "\n".join(lines))

    def cmd_main(self, chat_id, arg, **_):
        if self.current_thread_id(chat_id) is not None:
            return self.send(chat_id, "侧边话题固定绑定独立会话；General 才是主对话。")
        self.send(chat_id, "💬 当前就是<b>主对话（General）</b>。")

    def cmd_new(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        thread_id = self.current_thread_id(chat_id)
        if thread_id is None and not private_topics_enabled(self.state):
            with self.muse.gw() as g:
                d = backend.session_start(g, arg.strip() or None)
            sid = d.get("session_id") or d.get("id") or (d.get("session") or {}).get("session_id")
            if not sid:
                return respond(chat_id, "⚠️ Muse 未返回会话 ID。")
            self.set_chat(chat_id, sid, arg.strip() or "新聊天")
            return respond(chat_id, f"🆕 已进入新的分支聊天：<b>{esc(arg.strip() or '新聊天')}</b>")
        if thread_id is None:
            return respond(chat_id, "General 固定为主对话；如需开启侧边临时会话，请在侧边栏手动新建一个话题。")
        with self.lock:
            topic = self._topic_state(chat_id, thread_id, create=True)
            topic["side_session_enabled"] = True
            if arg.strip():
                topic["title"] = arg.strip()[:120]
                topic["updated_at"] = self.clock()
        try:
            created = self.ensure_topic_session(chat_id, thread_id, arg.strip(), force_new=True)
        except RuntimeError as error:
            return respond(chat_id, str(error), html=False)
        respond(chat_id, f"🆕 已为侧边话题创建新的 Muse 会话：<b>{esc(created['title'])}</b>")

    def cmd_topic(self, chat_id, arg, **_):
        thread_id = self.current_thread_id(chat_id)
        if thread_id is None:
            entries = self.state.get("topic_chats", {}).get(self.profile, {}).get(str(chat_id), {})
            parts = arg.strip().split()
            if parts and parts[0].lower() in ("clear", "unbind", "解除", "清理"):
                target = parts[1] if len(parts) > 1 else None
                if not target or not target.isdecimal() or int(target) <= 1:
                    return self.send(chat_id, "用法：/topic clear <话题 ID>")
                unbound = self.unbind_topic_session(chat_id, int(target))
                return self.send(chat_id, "已解除话题映射；该话题下次发消息时会创建新的 side session。"
                                 if unbound else "未找到该话题的映射。")
            if not entries:
                return self.send(chat_id, "当前是主对话（General），尚无已记录的侧边话题。")
            lines = [f"侧边话题（{len(entries)}）："]
            lines.extend(f"• {esc(item.get('title') or key)} · {esc(item.get('status') or 'open')} · ID {key}"
                         for key, item in sorted(entries.items()))
            return self.send(chat_id, chr(10).join(lines))
        parts = arg.strip().lower().split()
        if parts and parts[0] in ("clear", "unbind", "解除", "清理"):
            unbound = self.unbind_topic_session(chat_id, thread_id)
            return self.send(chat_id, "已解除此话题的会话映射；下次发消息时会创建新的 side session。"
                             if unbound else "此话题当前没有会话映射。")
        cs = self.chat_state(chat_id)
        self.send(chat_id, f"当前为侧边话题：<b>{esc(cs.get('title') or thread_id)}</b>\n"
                           f"话题 ID：<code>{thread_id}</code> · 状态："
                           f"{esc(cs.get('status') or 'open')}\n"
                           "使用 /topic clear 可解除此话题映射。")

    def _sessions(self):
        with self.muse.gw() as g:
            rows = backend.session_rows(g.call_json("sessions.list"))
        threads = sorted((r for r in rows if r["thread"]), key=lambda r: r["updated"] or "", reverse=True)
        threads.sort(key=lambda r: not r["pinned"])
        return threads

    def cmd_chats(self, chat_id, arg, **_):
        self.show_chats(chat_id, None, 0)

    def show_chats(self, chat_id, mid, page, from_panel=False):
        if self.current_thread_id(chat_id) is None and private_topics_enabled(self.state):
            text = ("General 固定绑定 Muse 主对话，不能切换为 side session。"
                    "请在 Telegram 侧边栏手动新建话题，机器人会为该话题创建独立会话。")
            rows = [[panel.action(self, "查看侧边话题映射", "topic", back="chats")]]
            if from_panel:
                return panel.card(self, chat_id, mid, "<b>聊天管理</b>\n\n" + text,
                                  rows, "home")
            return self.send(chat_id, text, keyboard(rows), html=False)
        rows = self._sessions()
        cur = self.chat_state(chat_id)["session_id"]
        pages = max(1, (len(rows) + CHATS_PAGE - 1) // CHATS_PAGE)
        page = max(0, min(page, pages - 1))
        btns = [[button("💬 主聊天" + (" ✓" if not cur else ""), self.cb("open", None, "主聊天", from_panel))]]
        for r in rows[page * CHATS_PAGE:(page + 1) * CHATS_PAGE]:
            label = ("📌 " if r["pinned"] else "") + (r["title"] or "未命名")
            if r["session_id"] == cur:
                label += " ✓"
            btns.append([button(label, self.cb("open", r["session_id"], r["title"] or "未命名", from_panel))])
        nav = []
        if page > 0:
            nav.append(button("◀ 上一页", self.cb("chats_page", page - 1, from_panel)))
        if page < pages - 1:
            nav.append(button("下一页 ▶", self.cb("chats_page", page + 1, from_panel)))
        btns.append(nav)
        text = f"共 {len(rows)} 个分支聊天，第 {page + 1}/{pages} 页。点击打开聊天。"
        if from_panel:
            btns.append([panel.action(self, "🆕 新建聊天", "new", back="chats"),
                         panel.action(self, "📜 最近消息", "history", back="chats")])
            btns.append([panel.link("当前聊天设置", "thread")])
            return panel.card(self, chat_id, mid, "<b>聊天管理</b>\n\n" + text, btns, "home")
        if mid:
            self.edit(chat_id, mid, text, keyboard(btns), html=False)
        else:
            self.send(chat_id, text, keyboard(btns), html=False)

    def cb_chats_page(self, chat_id, mid, page, from_panel=False):
        self.show_chats(chat_id, mid, page, from_panel)

    def cb_open(self, chat_id, mid, session_id, title, from_panel=False):
        if self.current_thread_id(chat_id) is None and private_topics_enabled(self.state):
            return self.send(chat_id, "General 固定为主对话；只有侧边话题可以绑定 side session。")
        self.set_chat(chat_id, session_id, title)
        if from_panel:
            return panel.card(self, chat_id, mid, f"💬 已切换到<b>{esc(title)}</b>。直接发消息即可聊天。",
                              [], "chats")
        self.send(chat_id, f"💬 已切换到<b>{esc(title) if session_id else '主聊天'}</b>。")
        self.cmd_history(chat_id, "3")

    def cmd_history(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        from ..wait import clean_text
        n = max(1, min(int(arg) if arg.strip().isdigit() else 10, 50))
        cs = self.chat_state(chat_id)
        if cs.get("thread_id") is not None and not cs.get("session_id"):
            return respond(chat_id, "此侧边话题尚未绑定 Muse 会话。发送普通消息或使用 /new 创建会话。")
        msgs = []
        for e in self.muse.history(cs["session_id"], n * 3):
            name, t = e.get("event_name"), ev_text(e)
            if t and name in ("message.user", "message.assistant"):
                msgs.append(("🧑 你" if name == "message.user" else "🤖 Muse", clean_text(t)))
        msgs = msgs[-n:]
        if not msgs:
            return respond(chat_id, "这个聊天还没有消息。")
        text = "\n\n".join(f"{who}: {t}" for who, t in msgs)
        body = f"📜 {cs['title']}\n\n{text}"
        if reply and len(body) <= CHUNK:
            return reply(chat_id, body, html=False)
        self.reply_long(chat_id, body, stem="history.txt")

    def cmd_unread(self, chat_id, arg, **_):
        d = self.muse.call("chat.unread_count")
        self.send(chat_id, f"<pre>{esc(json.dumps(d, indent=1, ensure_ascii=False)[:3500])}</pre>")

    def _current_thread(self, chat_id):
        cs = self.chat_state(chat_id)
        if not cs["session_id"]:
            self.send(chat_id, "这个命令只能用于分支聊天。请用 /chats 打开一个，或用 /new 新建。")
            return None
        return cs

    def _session_op(self, chat_id, kind, title=None):
        cs = self._current_thread(chat_id)
        if cs:
            with self.muse.gw() as g:
                backend.session_op(g, kind, cs["session_id"], title)
        return cs

    def cmd_rename(self, chat_id, arg, **_):
        if not arg:
            return self.send(chat_id, "用法：/rename &lt;新标题&gt;")
        cs = self._session_op(chat_id, "rename", arg)
        if cs:
            self.set_chat(chat_id, cs["session_id"], arg)
            self.send(chat_id, f"✏️ 已重命名为<b>{esc(arg)}</b>")

    def cmd_pin(self, chat_id, arg, **_):
        if self._session_op(chat_id, "pin"):
            self.send(chat_id, "📌 已置顶。")

    def cmd_unpin(self, chat_id, arg, **_):
        if self._session_op(chat_id, "unpin"):
            self.send(chat_id, "已取消置顶。")

    def cmd_unarchive(self, chat_id, arg, **_):
        if self._session_op(chat_id, "unarchive"):
            self.send(chat_id, "📤 已取消归档。")

    def cmd_archive(self, chat_id, arg, **_):
        thread_id = self.current_thread_id(chat_id)
        if self._session_op(chat_id, "archive"):
            if thread_id is not None:
                self.unbind_topic_session(chat_id, thread_id)
                self.send(chat_id, "🗄 已归档此侧边话题的 Muse 会话；下次发消息时会创建新的 side session。")
            else:
                self.send(chat_id, "🗄 已归档。")

    def cmd_delete(self, chat_id, arg, **_):
        cs = self._current_thread(chat_id)
        if cs:
            self.send(chat_id, f"要永久删除分支聊天 <b>{esc(cs['title'])}</b> 吗？",
                      keyboard([[button("🗑 确认删除", self.cb("delete", cs["session_id"])),
                                 button("取消", self.cb("noop"))]]))

    def cb_delete(self, chat_id, mid, session_id):
        with self.muse.gw() as g:
            backend.session_op(g, "delete", session_id)
        thread_id = self.current_thread_id(chat_id)
        if thread_id is not None:
            self.unbind_topic_session(chat_id, thread_id, session_id)
        elif self.chat_state(chat_id)["session_id"] == session_id:
            self.set_chat(chat_id, None, "主聊天")
        self.edit(chat_id, mid, "🗑 已删除分支聊天。", html=False)

    def cb_noop(self, chat_id, mid, *a):
        if mid:
            self.edit(chat_id, mid, "已取消。", html=False)

    def cmd_approvals(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        with self.muse.gw() as g:
            pend = backend.pending_approvals(g)
        if not pend:
            return respond(chat_id, "没有待审批请求。"
                             + ("自动审批已开启（总是允许）。" if self.auto_approve else "自动审批已关闭。"))
        if reply:
            items, nav = panel.paginate(self, pend, arg, "approvals", "home")
            rows = []
            for a in items:
                d = describe_approval(a)
                rows.append([button(d.get("title") or d["approval_id"], self.cb("panel_approval", d))])
            return reply(chat_id, f"<b>待审批</b> · {len(pend)} 项\n点选请求查看详情。", keyboard(rows + [nav]))
        for a in pend:
            d = describe_approval(a)
            respond(chat_id, self.approval_text(d), self.approval_markup(d))
        if len(pend) > 1:
            respond(chat_id, "也可以批量处理：",
                      keyboard([[button("✅ 全部设为总是允许", self.cb("approve_all"))]]))

    def cb_panel_approval(self, chat_id, mid, approval):
        row = self.approval_row(approval, from_panel=True)
        panel.card(self, chat_id, mid, self.approval_text(approval), [row], "home")

    def cmd_topics(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        a = arg.strip().lower()
        if a in ("on", "off"):
            with self.lock:
                self.state["private_topics"] = a == "on"
                self.save_state()
            self.configure_private_topics()
        elif a not in ("", "status"):
            return respond(chat_id, "用法：/topics on|off|status")
        respond(chat_id, "私聊话题已<b>开启</b>，侧边话题是独立会话，主对话在 General。"
                if self.private_topics_enabled() else
                "私聊话题已<b>关闭</b>，所有消息都进主对话。发 /topics on 可开启。")

    def cmd_autoapprove(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        a = arg.strip().lower()
        parts = a.split()
        if parts and parts[0] == "once":
            if len(parts) > 2:
                return respond(chat_id, "用法：/autoapprove once on|off|status")
            if len(parts) == 1 or parts[1] == "status":
                pass
            elif parts[1] in ("on", "off"):
                on = parts[1] == "on"
                with self.lock:
                    self.state["auto_allow_once"] = on
                    self.save_state()
                cfg = backend.load_config()  # keep the CLI's setting for this profile in line
                cfg["auto_allow_once"] = on
                backend.save_config(cfg)
                self.muse.reload()
            else:
                return respond(chat_id, "用法：/autoapprove once on|off|status")
            respond(chat_id, (
                "备用选项「仅这一次」已<b>开启</b>。自动审批开启时，没有「总是允许」选项的请求会尝试仅允许一次。"
                if self.auto_allow_once else
                "备用选项「仅这一次」已<b>关闭</b>。没有「总是允许」选项的请求需手动处理。"
            ) + ("自动审批已<b>开启</b>。" if self.auto_approve else "自动审批已<b>关闭</b>。"))
            return
        if a in ("on", "always", "off"):
            on = a != "off"
            with self.lock:
                self.state["auto_approve"] = on
                self.save_state()
            cfg = backend.load_config()     # keep the CLI's setting for this profile in line
            cfg["auto_approve"] = "always" if on else "off"
            backend.save_config(cfg)
            self.muse.reload()
        elif a not in ("", "status"):
            return respond(chat_id, "用法：/autoapprove on|off|status")
        if self.auto_approve:
            respond(chat_id, "✅ 自动审批已<b>开启</b>，会优先选择「总是允许」。" +
                               ("没有该选项时，会尝试「仅这一次」。"
                                if self.auto_allow_once else ""))
        else:
            respond(chat_id, "自动审批已<b>关闭</b>，审批请求会发到这里，请点按钮处理。")

    def cmd_watch(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        a = arg.strip().lower()
        if a in ("on", "off"):
            with self.lock:
                self.state["watch"] = a == "on"
                self.save_state()
        on = self.state.get("watch")
        respond(chat_id, "👀 进度转发已<b>开启</b>，每隔几秒汇总发送工具和任务进度。"
                  if on else "👀 进度转发已<b>关闭</b>。")

    def cmd_files(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        cs = self.chat_state(chat_id)
        if cs.get("thread_id") is not None and not cs.get("session_id"):
            return respond(chat_id, "此侧边话题尚未绑定 Muse 会话，暂无侧边话题文件。")
        rows, seen = [], set()
        for r in reversed(backend.file_rows(self.muse.history(cs["session_id"], 40))):
            if r["path"] not in seen:
                seen.add(r["path"])
                rows.append(r)
        if not rows:
            return respond(chat_id, "最近的聊天消息里没有文件。")
        btns = [[button("📥 " + os.path.basename(r["path"].split("?")[0])[:50], self.cb("dl", r))]
                for r in rows[:12]]
        respond(chat_id, "最近的文件按时间从新到旧排列，点选即可下载。", keyboard(btns), html=False)

    def cb_dl(self, chat_id, mid, r):
        if (r.get("byte_len") or 0) > UPLOAD_LIMIT:
            return self.send(chat_id, "文件超过 Telegram 的 50 MB 限制，请用 muse-cli download 下载。")
        with self.muse.gw() as g:
            data = g.download_file(r)
        self.send_doc(chat_id, os.path.basename(r["path"].split("?")[0]) or "file", data)

    # /fs
    def cmd_fs(self, chat_id, arg, **_):
        from ..fs import fmt_size, norm
        try:
            parts = shlex.split(arg)
        except ValueError as e:
            return self.send(chat_id, f"⚠️ {esc(e)}")
        usage = ("用法：/fs ls [路径] · tree [路径] [深度] · cat|get|stat &lt;路径&gt; · "
                 "find &lt;名称&gt; · mkdir &lt;路径&gt; · mv &lt;源路径&gt; &lt;目标路径&gt; [-f] · rm [-r] &lt;路径&gt;")
        if not parts:
            return self.send(chat_id, usage)
        op, rest = parts[0].lower(), parts[1:]
        flags = {x for x in rest if x.startswith("-")}
        rest = [x for x in rest if not x.startswith("-")]
        path = rest[0] if rest else ""
        if op == "ls":
            ents = self.muse.fs(lambda fs: fs.list_dir(path))
            ents = [e for e in ents if "-a" in flags or not e["name"].startswith(".")]
            lines = [("📁 " if e.get("type") == "directory" else "📄 ") + e["name"]
                     + ("" if e.get("type") == "directory" else f"  {fmt_size(e.get('size'))}")
                     for e in ents]
            return self.reply_long(chat_id, f"/{norm(path)}\n" + ("\n".join(lines) or "（空）"),
                                   stem="ls.txt", pre=True)
        if op == "tree":
            depth = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 2
            rows = self.muse.fs(lambda fs: list(fs.walk(path, depth)))
            lines = ["  " * (lvl + 1) + e["name"] + ("/" if e.get("type") == "directory" else "")
                     for r, e, lvl in rows if not any(x.startswith(".") for x in r.split("/"))]
            return self.reply_long(chat_id, "/" + norm(path) + "\n" + "\n".join(lines),
                                   stem="tree.txt", pre=True)
        if op == "stat" and path:
            st = self.muse.fs(lambda fs: fs.stat(path))
            return self.reply_long(chat_id, json.dumps(st, indent=1, ensure_ascii=False), pre=True)
        if op == "find" and path:
            ents = self.muse.fs(lambda fs: fs.search(path, 50))
            lines = [e.get("path") or e.get("name") or json.dumps(e) for e in ents]
            return self.reply_long(chat_id, "\n".join(lines) or "未找到匹配项", stem="find.txt", pre=True)
        if op in ("cat", "get") and path:
            st = self.muse.fs(lambda fs: fs.stat(path))
            if st.get("kind") in ("dir", "directory") or st.get("type") == "directory":
                return self.send(chat_id, "这是文件夹。请用 /fs ls 查看内容，再选择其中的文件。")
        if op == "cat" and path:
            data = self.muse.fs(lambda fs: fs.read_file(path, max_bytes=5 * 1024 * 1024))
            name = os.path.basename(norm(path)) or "file"
            if b"\0" in data[:8192]:
                return self.send_doc(chat_id, name, data, caption=f"/{norm(path)}（二进制文件）")
            text = data.decode("utf-8", "replace")
            if len(text) > CHUNK:
                return self.send_doc(chat_id, name, data, caption=f"/{norm(path)}")
            return self.send(chat_id, f"<b>/{esc(norm(path))}</b>\n<pre>{esc(text) or '（空）'}</pre>")
        if op == "get" and path:
            data = self.muse.fs(lambda fs: fs.read_file(path))
            if len(data) > UPLOAD_LIMIT:
                return self.send(chat_id, "文件超过 Telegram 的 50 MB 限制。")
            return self.send_doc(chat_id, os.path.basename(norm(path)) or "file", data,
                                 caption=f"/{norm(path)}")
        if op == "mkdir" and path:
            self.muse.fs(lambda fs: fs.mkdir(path, parents=True))
            return self.send(chat_id, f"📁 已创建 <code>/{esc(norm(path))}</code>")
        if op == "mv" and len(rest) == 2:
            self.muse.fs(lambda fs: fs.move(rest[0], rest[1], overwrite="-f" in flags))
            return self.send(chat_id, f"已移动 <code>/{esc(norm(rest[0]))}</code> → "
                                      f"<code>/{esc(norm(rest[1]))}</code>")
        if op == "rm" and path:
            rec = bool(flags & {"-r", "-rf", "-R", "-fr"})
            what = " 及其中所有内容" if rec else ""
            return self.send(chat_id, f"确定删除 <code>/{esc(norm(path))}</code>{what}？",
                             keyboard([[button("🗑 确认删除", self.cb("fs_rm", norm(path), rec)),
                                        button("取消", self.cb("noop"))]]))
        self.send(chat_id, usage)

    def cb_fs_rm(self, chat_id, mid, path, recursive):
        self.muse.fs(lambda fs: fs.delete(path, recursive=recursive))
        self.edit(chat_id, mid, f"🗑 已删除 /{path}", html=False)

    def cmd_feed(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        n = int(arg) if arg.strip().isdigit() else 10
        rows = backend.feed_rows(self.muse.call("feed.list", query={"limit": n}), n)
        if not rows:
            return respond(chat_id, "暂无动态。")
        respond(chat_id, "📰 <b>动态</b>\n" + "\n".join(
            f"• {esc(r['title'] or '未命名')} <i>{esc(r['date'] or '')}</i>" for r in rows))

    def cmd_goals(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        rows = backend.goal_rows(self.muse.call("goals.list"))
        if not rows:
            return respond(chat_id, "暂无目标。")
        if reply:
            items, nav = panel.paginate(self, rows, arg, "goals", "tools")
            buttons = [[panel.action(self, r["title"] or "未命名", "goal", str(r["id"]), "tools")]
                       for r in items]
            return reply(chat_id, "<b>目标</b>\n点选目标查看详情。", keyboard(buttons + [nav]))
        respond(chat_id, "🎯 <b>目标</b>\n" + "\n".join(
            f"• {esc(r['title'] or '未命名')} [{esc(status_label(r['status']))}] <code>{esc(r['id'])}</code>"
            for r in rows) + "\n\n使用 /goal &lt;ID&gt; 查看详情")

    def cmd_goal(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        if not arg:
            return respond(chat_id, "用法：/goal &lt;ID&gt;，可用 /goals 查看目标 ID。")
        d = self.muse.call("goals.get", path_params={"id": arg.strip()})
        g = d.get("goal", d) if isinstance(d, dict) else {}
        head = ""
        if isinstance(g, dict):
            head = f"🎯 <b>{esc(g.get('title') or '')}</b> [{esc(status_label(g.get('status')))}]\n"
            if g.get("subtitle") or g.get("description"):
                head += esc(g.get("subtitle") or g.get("description")) + "\n"
        body = json.dumps(d, indent=1, ensure_ascii=False)
        if len(body) > 3000:
            respond(chat_id, head or "目标详情")
            return self.send_doc(chat_id, "goal.json", body.encode())
        respond(chat_id, f"{head}<pre>{esc(body)}</pre>")

    def cmd_ideas(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        rows = backend.idea_rows(self.muse.call("api.idea-cards.list"))
        if not rows:
            return respond(chat_id, "暂无点子。")
        if reply:
            buttons = [[button("▶️ 执行 · " + (r["title"] or "未命名"),
                               self.cb("idea_exec", r["id"], r["title"]))] for r in rows[:15]]
            return reply(chat_id, "<b>点子</b>\n点选要执行的点子。", keyboard(buttons))
        for r in rows[:15]:
            respond(chat_id, f"💡 <b>{esc(r['title'] or '未命名')}</b>"
                               + (f"\n<i>{esc(r['section'])}</i>" if r.get("section") else ""),
                      keyboard([[button("▶️ 执行", self.cb("idea_exec", r["id"], r["title"]))]]),
                      silent=True)

    def cb_idea_exec(self, chat_id, mid, idea_id, title):
        cs = self.chat_state(chat_id)
        if cs.get("thread_id") is not None and not cs.get("session_id"):
            return self.send(chat_id, "此侧边话题尚未绑定 Muse 会话。发送普通消息或使用 /new 创建会话。")
        with self.muse.gw() as g:
            backend.idea_execute(g, idea_id, cs["session_id"])
        self.send(chat_id, f"▶️ Muse 正在处理 <b>{esc(title or idea_id)}</b>。"
                           "完成后会把回复发到这里。")

    def cmd_usage(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        try:
            u = backend.summarize_usage(backend.fetch_usage(self.muse.config()))
        except AuthError as e:
            self.auth_problem(e)
            raise
        label = u["label"] or u["plan"] or "套餐"
        value = u["value_label"]
        if not value and u["used_percent"] is not None:
            value = f"已用 {u['used_percent']}%"
        lines = [f"📊 {label}：{value or status_label(u['state'])}"]
        if u["resets_at"]:
            lines.append(f"重置时间：{u['resets_at']}")
        if u["quota_status"] and u["quota_status"] != "SUFFICIENT":
            lines.append(f"配额状态：{u['quota_status']}")
        bonus = u["bonus_tokens"]
        lines.append(f"额外额度：{bonus['value_label']}（永久有效）" if bonus else "额外额度：无")
        if u["upgrade"] and not u["paid"]:
            lines.append("升级套餐：https://muse.ai/settings")
        respond(chat_id, esc("\n".join(lines)))

    def cmd_wake(self, chat_id, arg, **_):
        r = backend.wake_vm(self.muse.config())
        self.send(chat_id, f"⏰ 已请求唤醒虚拟机，HTTP 状态码为 {r.get('status')}"
                           f"<pre>{esc(json.dumps(r.get('body'), ensure_ascii=False)[:800])}</pre>")

    def cmd_profile(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        rows = backend.list_profiles()
        btns = [[button(("✓ " if r["active"] else "") + r["name"] + ("" if r["cookies"] else "（未登录）"),
                        self.cb("profile", r["name"], reply is not None))] for r in rows]
        respond(chat_id, f"当前配置为 <b>{esc(self.profile)}</b>，点选即可切换。", keyboard(btns))

    def cb_profile(self, chat_id, mid, name, from_panel=False):
        if from_panel:
            if name != self.profile:
                self.switch_profile(name)
            return panel.show(self, chat_id, mid, "settings", self.owner)
        if name == self.profile:
            return self.send(chat_id, f"当前已在使用 <b>{esc(name)}</b>。")
        self.switch_profile(name)
        self.send(chat_id, f"🔀 已切换到配置 <b>{esc(name)}</b>。"
                           f"当前聊天：{esc(self.chat_state(chat_id)['title'])}")

    def switch_profile(self, name):
        backend.validate_profile_name(name)
        self.stop_monitors()
        old_profile, old_muse = self.profile, self.muse
        preserve = any(getattr(t, "profile", None) == old_profile and
                       (not t.finished or t.delivering) for t in self.all_turns())
        with self.lock:
            self._cancel_auth_notice_locked()
            self.login_request = None
            backend.activate_profile(name)
            self.state["profile"] = name
            self.state.pop("auth_broken", None)
            self.save_state()
        if preserve:
            self.profile_muses[old_profile] = old_muse
            self.muse = Muse(connector=old_muse.connector)
            self.muse.on_auth_error = self.auth_problem
            self.muse.on_auth_ok = self.auth_ok
            self.muse.on_down = self.muse_down
            self.muse.on_up = self.muse_up
        self.muse.reload()
        self.ensure_monitors()

    def cmd_login(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        if chat_id != self.owner:
            return respond(chat_id, "请在与机器人的私聊中运行 /login。")
        with self.lock:
            self.login_request = (self.profile, time.monotonic() + 300)
        respond(chat_id, "🔑 请在 5 分钟内发送 <code>muse-cli auth export</code> 导出的 "
                           "<code>cookies.txt</code>，或粘贴完整的 Cookie 行。验证格式后会删除该消息。"
                           "可用 /cancel 取消，普通消息仍会发给 Muse。")

    def cmd_cancel(self, chat_id, arg, reply=None, **_):
        respond = reply or self.send
        if chat_id != self.owner:
            return respond(chat_id, "请在与机器人的私聊中取消登录。")
        with self.lock:
            self.login_request = None
        respond(chat_id, "已退出登录流程。")

    def check_login_document(self, chat_id, msg, media, pending):
        try:
            data, _ = self.api.download(media["file_id"], limit=1024 * 1024)
        except (ValueError, TelegramError, OSError):
            return self.send(chat_id, "读取附件失败。请重新发送，或用 /cancel 退出登录流程。")
        text = data.decode("utf-8-sig", errors="replace")
        if not looks_like_login(text):
            return self.upload_and_send(chat_id, msg, media, data)
        with self.lock:
            if self.login_request != pending or time.monotonic() >= pending[1]:
                return self.send(chat_id, "登录请求已失效，请重新运行 /login。")
            self.login_request = None
        self.take_cookies(chat_id, msg, pending[0], text)

    def take_cookies(self, chat_id, msg, profile, text=None):
        try:
            if text is None and msg.get("document"):
                data, _ = self.api.download(msg["document"]["file_id"], limit=1024 * 1024)
                text = data.decode("utf-8-sig")
            elif text is None:
                text = msg["text"]
            with self.lock:
                if self.profile != profile:
                    return self.send(chat_id, "当前配置已切换，请重新运行 /login。")
                backend.ensure_config_dir()
                path = backend.cookies_file()
                with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as tmp:
                    candidate = os.path.join(tmp, "cookies.txt")
                    with open(candidate, "w", encoding="utf-8") as fh:
                        fh.write(text.strip() + "\n")
                    os.chmod(candidate, 0o600)
                    header = load_cookies(candidate)
                    if not any(re.fullmatch(r"hatch_sess=[^\s;]+", item.strip())
                               for item in header.split(";")):
                        raise ValueError("missing session cookie")
                    candidate_cfg = dict(self.muse.config())
                    candidate_cfg["cookies_file"] = candidate
                    connector = self.muse.connector or backend.cli.connect
                    probe = connector(candidate_cfg)
                    try:
                        backend.status_data(probe)
                    finally:
                        probe.close()
                    if os.path.exists(path):
                        backup = os.path.join(tmp, "old")
                        shutil.copyfile(path, backup)
                        os.chmod(backup, 0o600)
                        os.replace(backup, path + ".bak")
                    os.replace(candidate, path)
        except (AuthError, GatewayError, TimeoutError, ValueError):
            return self.send(chat_id, "登录信息无效。请用 /login 重试，并提供含有效 hatch_sess 的 Cookie。")
        except (TelegramError, OSError):
            return self.send(chat_id, "读取或保存登录信息失败，请用 /login 重试。")
        except Exception as e:  # noqa: BLE001 - failed validation must preserve the old cookie
            log.warning("candidate cookie validation failed (%s); existing cookie retained",
                        type(e).__name__)
            return self.send(chat_id, "无法验证新的登录信息，原有 Cookie 未更改。请用 /login 重试。")
        try:
            self.api.call("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
        except Exception:  # noqa: BLE001
            self.send(chat_id, "无法自动删除含 Cookie 的消息，请手动删除。")
        self.muse.reset()      # new cookies: reconnect with them
        try:
            with self.muse.gw() as g:
                st = backend.status_data(g)
            self.send(chat_id, f"✅ 已保存 Cookie，登录验证成功。虚拟机为 <code>{esc(st.get('vm_id'))}</code>。")
            self.ensure_monitors(restart=True)
        except Exception as e:  # noqa: BLE001
            self.send(chat_id, f"⚠️ Cookie 已保存，但连接 Muse 失败：{esc(str(e)[:300])}")

    def cmd_update(self, chat_id, arg, msg=None, **_):
        from ..update import upgrade_argv
        argv = upgrade_argv()
        self.send(chat_id, f"⬆️ 正在运行 <code>{esc(' '.join(argv))}</code>…")
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=900)
            output, rc = (r.stdout + r.stderr)[-3000:], r.returncode
        except (OSError, subprocess.TimeoutExpired) as e:
            output, rc = str(e), 1
        self.send(chat_id, f"<pre>{esc(output.strip() or '（无输出）')}</pre>\n退出码：{rc}")
        if rc != 0:
            return self.send(chat_id, "⚠️ 更新失败，机器人仍在运行原版本。")
        self.send(chat_id, "♻️ 正在重启机器人…")
        self.restart()

    def restart(self):
        """Re-exec this process with the upgraded code (same systemd unit)."""
        if self.restart_hook:
            return self.restart_hook()
        try:   # confirm the offset so /update is not replayed after the restart
            if self.state.get("offset"):
                self.api.call("getUpdates", offset=self.state["offset"], timeout=0, _http_timeout=10)
        except Exception:  # noqa: BLE001
            pass
        self.stopping = True
        self.stop_monitors()
        argv = [sys.executable, "-m", "muse_cli"] + sys.argv[1:]
        log.info("restarting: %s", " ".join(argv))
        os.execv(sys.executable, argv)

    def cmd_raw(self, chat_id, arg, **_):
        from ..gateway import ROUTES
        method, _, body = arg.strip().partition(" ")
        if not method:
            return self.send(chat_id, "用法：/raw &lt;方法&gt; [JSON 请求体]。路径参数写在 "
                                      "<code>{\"_params\": {...}}</code>")
        if method not in ROUTES:
            return self.send(chat_id, f"未知方法 <code>{esc(method)}</code>，共有 {len(ROUTES)} 个已知方法。")
        try:
            payload = json.loads(body) if body.strip() else None
        except ValueError as e:
            return self.send(chat_id, f"⚠️ JSON 格式有误：{esc(e)}")
        pp = None
        if isinstance(payload, dict) and isinstance(payload.get("_params"), dict):
            pp = payload.pop("_params")
        with self.muse.gw() as g:
            res = backend.raw_call(g, method, payload, pp)
        text = res if isinstance(res, str) else json.dumps(res, indent=1, ensure_ascii=False)
        self.reply_long(chat_id, text, stem=f"{method}.json", pre=True)

    # -- background monitor --------------------------------------------------------
    def monitored_sessions(self):
        with self.lock:
            topics = self.state.get("topic_chats", {}).get(self.profile, {})
            allowed = self.allowed
            topic_sessions = set()
            for chat, entries in topics.items():
                try:
                    if int(chat) not in allowed:
                        continue
                except (TypeError, ValueError):
                    continue
                topic_sessions.update(topic.get("session_id") for topic in entries.values()
                                      if topic.get("session_id"))
            return {None} | topic_sessions

    def session_routes(self, session_id):
        with self.lock:
            main_chats = self.state.get("dm_chats", {}).get(self.profile, {})
            topics = self.state.get("topic_chats", {}).get(self.profile, {})
            allowed = self.allowed
            routes = ([(int(chat), None, "主对话（General）") for chat in main_chats
                       if self._allowed_route_chat(chat, allowed) is not None]
                      if session_id is None else [])
            if session_id is not None:
                for chat, entries in topics.items():
                    if self._allowed_route_chat(chat, allowed) is None:
                        continue
                    for thread, item in entries.items():
                        if item.get("session_id") == session_id:
                            routes.append((int(chat), int(thread),
                                           str(item.get("title") or f"话题 {thread}")))
        routes = list(dict.fromkeys(routes))
        if session_id is None and not routes and self.owner:
            routes.append((self.owner, None, "主对话（General）"))
        return routes

    @staticmethod
    def _allowed_route_chat(chat_id, allowed):
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return None
        return chat_id if chat_id in allowed else None

    def _chat_is_allowed(self, chat_id):
        return self._allowed_route_chat(chat_id, self.allowed) is not None

    def ensure_monitors(self, restart=False):
        if self.sync or self.stopping:
            return
        if restart:
            self.stop_monitors()
        want = self.monitored_sessions()
        with self.lock:
            for sid in list(self.monitors):
                if sid not in want:
                    self.monitors.pop(sid).stop()
            for sid in want:
                m = self.monitors.get(sid)
                if m is None or not m.is_alive():
                    m = Monitor(self, sid)
                    self.monitors[sid] = m
                    m.start()
        self.ensure_background_sweeper()

    def ensure_background_sweeper(self):
        """Start the turn/stream-independent background reply sweep."""
        if self.sync or self.stopping:
            return
        with self.lock:
            if self._sweep_thread is not None and self._sweep_thread.is_alive():
                return
            self._sweep_stop = threading.Event()
            self._sweep_thread = threading.Thread(
                target=self._background_sweep_loop, args=(self._sweep_stop,),
                daemon=True, name="tg-background-sweep")
            self._sweep_thread.start()

    def _background_sweep_loop(self, stop_ev):
        while not stop_ev.wait(self.background_sweep_interval):
            self.sweep_background_once()

    def sweep_background_once(self):
        """Backfill ledger-missing replies in every monitored session.

        Independent of turns and subscribe-stream events: a reply that
        appears between turns is picked up on the next sweep. Sessions
        with a running/delivering turn are left to that turn."""
        for sid in self.monitored_sessions():
            if self.session_busy(sid):
                continue
            try:
                self.check_background(sid, BACKGROUND_SWEEP_LIMIT)
            except AuthError:
                pass
            except Exception as e:  # noqa: BLE001
                log.warning("background sweep: %s", e)

    def stop_monitors(self):
        self._sweep_stop.set()
        with self.lock:
            for m in self.monitors.values():
                m.stop()
            self.monitors.clear()

    def check_background(self, session_id, limit=15):
        """Serialize Monitor/sweep checks per session.

        Both paths can run at once; without this lock they can both see a
        reply as absent from the ledger and deliver it twice."""
        with self.lock:
            lock = self._background_locks.setdefault(session_id, threading.RLock())
        with lock:
            return self._check_background_locked(session_id, limit)

    def _check_background_locked(self, session_id, limit=15):
        """Forward complete assistant messages absent from the delivery ledger."""
        from ..wait import clean_text
        self.prune_ledger()
        self.prune_ledger()
        if self.session_busy(session_id):
            return
        evs = self.muse.history(session_id, limit)
        if self.session_busy(session_id):
            return
        top = max((e.get("seq") or 0 for e in evs), default=0)
        routes = self.session_routes(session_id)
        target_chats = {chat for chat, _thread, _title in routes}
        targets = routes
        if not targets:
            return

        bucket = self._ledger_bucket(session_id)
        if (not bucket or (not bucket.get("legacy_migrated")
                           and not bucket.get("entries"))):
            self.seed_ledger(session_id, top)
            return
        boundary = int(bucket.get("legacy_through", 0))
        mine = [e for e in evs if (e.get("seq") or 0) > boundary
                and e.get("event_name") == "message.assistant" and ev_text(e)]
        writing = [e for e in mine if not _payload(e).get("status")]
        # Grace: text present but status never flips to completed (the
        # message is updated in place, status lags). If the same text is
        # unchanged for STATUS_GRACE, deliver it instead of dropping it
        # forever once the turn ends and nobody rechecks.
        now = self.clock()
        graced = set()
        for e in writing:
            seq = e.get("seq") or 0
            key = (session_id, seq)
            text = ev_text(e)
            seen = self._writing_seen.get(key)
            if seen and seen[0] == text:
                if now - seen[1] >= STATUS_GRACE:
                    graced.add(seq)
            else:
                self._writing_seen[key] = (text, now)
        for key in [k for k in self._writing_seen
                    if k[0] == session_id and k[1] not in
                    {(e.get("seq") or 0) for e in writing}]:
            del self._writing_seen[key]
        writing = [e for e in writing if (e.get("seq") or 0) not in graced]
        valid_seqs = {r["seq"] for r in replies_after(evs, boundary, upto=top) if r.get("text")}
        valid_seqs |= graced
        # Proactive pushes (reply_to pointing at the message itself) are dropped
        # by replies_after, and a turn only delivers the ones that arrive while
        # it runs. Everything else lands here: completed, has text, not in the
        # ledger. The ledger keeps this from repeating a turn's own delivery.
        pushes = {e.get("seq") or 0 for e in mine
                  if str((_payload(e) or {}).get("status") or "").lower() == "completed"
                  and ev_text(e) and not _payload(e).get("is_thread")}
        valid_seqs |= pushes
        new = [e for e in mine if (e.get("seq") or 0) in valid_seqs]
        if writing:                 # still being written: pick it up once complete
            top = min(e.get("seq") or 0 for e in writing) - 1
            new = [e for e in new if (e.get("seq") or 0) <= top]
        user_seqs = sorted(e.get("seq") or 0 for e in evs
                           if e.get("event_name") == "message.user")

        def turn_of(seq):
            earlier = [user_seq for user_seq in user_seqs if user_seq < seq]
            return earlier[-1] if earlier else seq

        media = media_from_events(evs, boundary, top)
        new = [e for e in new if not all(
            self.ledger_sent(session_id, e.get("seq"), chat_id=chat_id)
            for chat_id in target_chats)]
        # The ledger alone is not enough: a file claimed/sent by the live or
        # turn-end path may have no complete ledger mark yet (async upload),
        # and re-queueing it here is how duplicates happened. Skip anything
        # already claimed for every target; a definite failure releases the
        # claim, so a later sweep still retries those.
        user_seqs_hint = sorted(e.get("seq") or 0 for e in evs
                                if e.get("event_name") == "message.user")

        def turn_hint(seq):
            earlier = [u for u in user_seqs_hint if u < seq]
            return earlier[-1] if earlier else seq   # == seq: hint unknown

        media = [(seq, resource) for seq, resource in media if not all(
            self.ledger_sent(session_id, seq, chat_id=chat_id)
            or self.media_claimed(chat_id, session_id, seq, resource,
                                  turn_seq=turn_hint(seq))
            for chat_id in target_chats)]
        if not new and not media:
            # Do not advance past a sequence that may become visible in history later.
            return
        title = next((route_title for _chat, _thread, route_title in targets),
                     "主对话（General）" if session_id is None else "侧边话题")
        items = sorted([(e.get("seq") or 0, 0, "text", e) for e in new]
                       + [(q, 1, "media", r) for q, r in media], key=lambda x: (x[0], x[1]))
        media_by_seq = collections.defaultdict(list)
        for seq, resource in media:
            media_by_seq[seq].append(resource)
        # turn_hint is only a boundary hint for claim resolution (is there a
        # user message between this reference and an earlier claim?), never
        # part of the claim key: window size changes the hint, and keying on
        # it resent the same file. See _resolve_media_record.
        turn_of = turn_hint

        def mark_media_delivered(chat_id, seq, resource, turn_seq, resources):
            if not self.media_sent(chat_id, session_id, seq, resource, turn_seq=turn_seq):
                return
            self.mark_ledger_sent(
                session_id, seq, chat_id=chat_id,
                chunk=f"media:{backend.resource_identity(resource)}", complete=False)
            if all(self.media_sent(chat_id, session_id, seq, item, turn_seq=turn_seq)
                   for item in resources):
                self.mark_ledger_sent(session_id, seq, chat_id=chat_id, complete=True)

        for seq, _o, kind, val in items:
            for chat_id, thread_id, route_title in targets:
                if kind == "text" and self.ledger_sent(session_id, seq, chat_id=chat_id):
                    continue
                here = self.chat_state(chat_id, thread_id)["session_id"] == session_id
                if kind == "media":
                    turn_seq = turn_of(seq)
                    resources = tuple(media_by_seq[seq])
                    self._queue_send_media(
                        chat_id, session_id, seq, val,
                        prefix="" if here else f"Muse · {title}: ", turn_seq=turn_seq,
                        thread_id=thread_id,
                        on_complete=lambda chat_id=chat_id, seq=seq, val=val,
                        turn_seq=turn_seq, resources=resources: mark_media_delivered(
                            chat_id, seq, val, turn_seq, resources))
                    continue
                text = clean_text(ev_text(val))
                markup = None if here else keyboard([[button("打开此聊天",
                                                             self.cb("open", session_id, title))]])
                self.send_md(chat_id, f"💬 Muse · {title}:\n\n{text}", markup,
                             _ledger={"profile": self.profile, "session_id": session_id,
                                      "seq": seq}, thread_id=thread_id)
        for seq, resources in media_by_seq.items():
            for chat_id, _thread_id, _route_title in targets:
                if all(self.media_sent(chat_id, session_id, seq, resource,
                                       turn_seq=turn_of(seq))
                       for resource in resources):
                    self.mark_ledger_sent(session_id, seq, chat_id=chat_id, complete=True)

    def watch_event(self, ev, chat_id=None, thread_id=None):
        if not self.state.get("watch"):
            return
        line = watch_line(ev)
        if line:
            with self.lock:
                self.watch_buf.append((chat_id, thread_id, line))

    def flush_watch(self, force=False):
        with self.lock:
            if not self.watch_buf or (not force and self.clock() - self.watch_last < WATCH_FLUSH):
                return
            entries, self.watch_buf = self.watch_buf, []
            self.watch_last = self.clock()
        grouped = collections.defaultdict(list)
        for chat_id, thread_id, line in entries:
            grouped[(chat_id, thread_id)].append(line)
        for (chat_id, thread_id), lines in grouped.items():
            if chat_id is not None and not self._chat_is_allowed(chat_id):
                log.info("dropping cached watch update for revoked chat=%s", chat_id)
                continue
            if len(lines) > 20:
                lines = lines[:20] + [f"（另有 {len(lines) - 20} 条进度）"]
            text = "\n".join(lines)
            if chat_id is None:
                self.notify(text, silent=True, html=False)
            else:
                self.send(chat_id, text, silent=True, html=False, thread_id=thread_id)

    # -- main loop -------------------------------------------------------------
    def cleanup_stale_status(self):
        """Delete status bubbles a previous run left in the chat."""
        saved = dict(self.state.get("status_msgs") or {})
        if not saved:
            return
        for route, mid in saved.items():
            chat, _, thread_id = str(route).partition(":")
            try:
                self.api.call("deleteMessage", chat_id=int(chat), message_id=mid)
                log.info("cleaned stale status message chat=%s thread=%s id=%s",
                         chat, thread_id or None, mid)
            except Exception as e:  # noqa: BLE001 - it is fine if it is already gone
                log.debug("stale status already gone chat=%s: %s", chat, e)
        self.state["status_msgs"] = {}
        self.save_state()

    def register_commands(self):
        try:
            self.api.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
        except Exception as e:  # noqa: BLE001
            log.warning("setMyCommands failed: %s", e)

    def configure_private_topics(self, me=None):
        """Best-effort Bot API 10.5 defaults; topic support never gates startup.

        Topics are off unless enabled by saved state or MUSE_TG_TOPICS=1.
        By default actively turn them off so clients that auto-create a
        topic per message cannot split the main conversation."""
        if not self.private_topics_enabled():
            try:
                setter = getattr(self.api, "set_my_settings", None)
                settings = {"has_topics_enabled": False,
                            "allows_users_to_create_topics": False,
                            "has_topic_sidebar": False}
                if setter:
                    setter(**settings)
                else:
                    self.api.call("setMySettings", **settings)
                log.info("private topic mode disabled (use /topics on to enable)")
            except Exception as e:  # noqa: BLE001
                log.warning("disabling private topics failed: %s", e)
            return {"enabled": False, "sidebar": False,
                    "allows_users_to_create_topics": False,
                    "configured": False, "opt_in": False}
        status = {"enabled": False, "sidebar": False,
                  "allows_users_to_create_topics": False,
                  "group_privacy": "unchanged (private-chat-only connector)"}
        get_me = getattr(self.api, "get_me", None)
        setter = getattr(self.api, "set_my_settings", None)

        def read_me():
            return get_me() if get_me else self.api.call("getMe")

        def set_settings(settings):
            if setter:
                return setter(**settings)
            return self.api.call("setMySettings", **settings)

        levels = (
            # This connector rejects groups, so least privilege omits
            # can_read_all_group_messages from every private-topic request.
            ("full", {"has_topics_enabled": True, "allows_users_to_create_topics": True,
                      "has_topic_sidebar": True}),
            ("topics_without_sidebar", {"has_topics_enabled": True,
                                         "allows_users_to_create_topics": True}),
            ("topics_only", {"has_topics_enabled": True}),
        )

        try:
            me = me if isinstance(me, dict) else read_me()
            status.update(enabled=me.get("has_topics_enabled") is True,
                          sidebar=me.get("has_topic_sidebar") is True,
                          allows_users_to_create_topics=(
                              me.get("allows_users_to_create_topics") is True))
            if not (status["enabled"] and status["sidebar"]
                    and status["allows_users_to_create_topics"]):
                attempted, fallback_errors = [], []
                for index, (level, settings) in enumerate(levels):
                    attempted.append(level)
                    try:
                        set_settings(settings)
                    except TelegramError as error:
                        if error.code != 400 or index == len(levels) - 1:
                            raise
                        fallback_errors.append(str(error)[:200])
                        log.warning("setMySettings %s rejected with 400; retrying reduced private-topic settings",
                                    level)
                        continue
                    me = read_me()
                    status.update(enabled=me.get("has_topics_enabled") is True,
                                  sidebar=me.get("has_topic_sidebar") is True,
                                  allows_users_to_create_topics=(
                                      me.get("allows_users_to_create_topics") is True))
                    status["settings_level"] = level
                    break
                status["settings_attempts"] = attempted
                if fallback_errors:
                    status["fallback_errors"] = fallback_errors
            else:
                status["settings_level"] = "already_enabled"
            status["configured"] = bool(status["enabled"] and status["sidebar"]
                                        and status["allows_users_to_create_topics"])
            if not status["configured"]:
                status["message"] = ("Telegram 私聊话题设置未完全启用或确认；继续以 Main 模式运行。"
                                     "兼容降级不会修改群组隐私设置。")
                log.warning("private topic mode not confirmed by Bot API: %s", status)
            else:
                log.info("private topic mode and sidebar enabled")
        except Exception as error:  # noqa: BLE001 - old Bot API / 400 must not stop the bot
            status["configured"] = False
            status["error"] = str(error)[:300]
            status["message"] = "Telegram 私聊话题设置不可用，已降级为普通 Main 私聊。"
            log.warning("cannot enable Telegram private topics; continuing in Main mode: %s", error)
        status["checked_at"] = self.clock()
        with self.lock:
            self.state["topic_settings"] = status
            try:
                self.save_state()
            except OSError as error:
                log.warning("cannot persist Telegram topic settings state: %s", error)
        return status

    def poll_once(self, offset, sleep=time.sleep):
        """One getUpdates round; returns (new_offset, backoff_hint). Never raises."""
        try:
            ups = self.api.call("getUpdates", offset=offset, timeout=25,
                                allowed_updates=["message", "callback_query"], _http_timeout=40)
        except TelegramError as e:
            if e.code in (401, 404):
                log.error("Telegram rejected the bot token (%s); fix it with `%s`", e.code,
                          backend.cli_cmd("telegram setup"))
                return offset, 60
            if e.code == 409:
                # Another instance owns this bot token. Continuing would
                # double-send files from both sweeps; exit instead.
                log.error("another process is polling this bot (409 Conflict); exiting")
                self.stopping = True
                return offset, 0
            log.warning("getUpdates: %s", e)
            return offset, -1
        except Exception as e:  # noqa: BLE001 - network: back off and retry
            log.warning("getUpdates failed: %s", e)
            return offset, -1
        for u in ups or []:
            offset = u["update_id"] + 1
            with self.lock:
                self.state["offset"] = offset
                self.save_state()
            try:
                self.handle_update(u)
            except Exception:  # noqa: BLE001 - one bad update never stops the loop
                log.exception("update %s failed", u.get("update_id"))
        return offset, 0

    def acquire_instance_lock(self):
        """Hold an exclusive flock for the process lifetime.

        Two instances polling one bot token each sweep history and send the
        same files, overwriting each other's state. The second instance
        must exit, not compete. Returns the lock fd (kept open)."""
        path = os.path.join(self.home, LOCK_NAME)
        os.makedirs(self.home, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:                      # Windows fallback
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise SystemExit(
                "已有另一个 muse-cli telegram 实例在运行（单实例锁被占用），"
                "本进程退出，避免两个实例重复发送文件。") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._instance_lock = fd
        return fd

    def run(self):
        self.acquire_instance_lock()
        get_me = getattr(self.api, "get_me", None)
        me = get_me() if get_me else self.api.call("getMe")
        self.configure_private_topics(me)
        log.info("bot @%s up (muse-cli %s, profile %s, owner %s, %d allowed)",
                 me.get("username"), __version__, self.profile, self.owner, len(self.allowed))
        self.cleanup_stale_status()
        self.register_commands()
        self.muse.warm()           # first message should not pay for connect + handshake
        self.muse.start_heartbeat()
        self.ensure_monitors()
        offset = self.state.get("offset")
        backoff = 1
        while not self.stopping:
            offset, hint = self.poll_once(offset)
            if hint == 0:
                backoff = 1
            elif hint > 0:
                time.sleep(hint)
            else:
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)


class Monitor(threading.Thread):
    """Long-lived chat.subscribe on one conversation: background replies,
    approvals and /watch events. Reconnects with backoff."""

    def __init__(self, bot, session_id):
        super().__init__(daemon=True, name=f"tg-monitor-{session_id or MAIN}")
        self.bot = bot
        self.session_id = session_id
        self.stop_ev = threading.Event()
        self.dirty_at = 0.0       # check once at start (sets the watermark); monotonic
        self.last_check = 0.0     # last background history check; monotonic
        self.last_progress = None  # monotonic time of the last scoped turn signal
        self.resumed = False      # after a drop: read further back in history

    def stop(self):
        self.stop_ev.set()

    def run(self):
        backoff = 2
        name = self.session_id or MAIN
        while not self.stop_ev.is_set():
            try:
                gw = self.bot.muse.connect()
            except AuthError:
                self.stop_ev.wait(300)
                continue
            except Exception as e:  # noqa: BLE001
                log.info("monitor %s: connect failed: %s", name, e)
                self.stop_ev.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 2
            self.last_progress = time.monotonic()
            try:
                body = {"capabilities": ["chat_cancel", "delta_stream"]}
                if self.session_id:
                    body["session_id"] = self.session_id
                gw.subscribe_raw("chat.subscribe", body=body, max_records=10**9, idle_timeout=MONITOR_IDLE,
                                 overall_timeout=MONITOR_OVERALL, on_record=self.on_record, should_stop=self.tick)
            except ConnectionError as e:
                # Dropped: resubscribe on the new connection and catch up on
                # anything said meanwhile from history (watermark + dedupe).
                log.info("monitor %s: connection dropped (%s); resubscribing", name, e)
                self.resumed = True
                self.dirty_at = time.monotonic() - 1.5
                self.stop_ev.wait(0.5)
            except Exception as e:  # noqa: BLE001
                log.warning("monitor %s: %s", name, e)
                self.stop_ev.wait(backoff)
            finally:
                gw.close()

    def _scoped_progress(self, ev):
        """True for a turn signal in this monitor's conversation.

        Only message/delta/task/agent records scoped to this session count:
        sessions.updated/tasks.updated arrive on every scoped subscribe and
        say nothing about a turn, and keepalives carry no event at all."""
        name = event_name(ev) or ""
        if name in ("sessions.updated", "tasks.updated"):
            return False
        if not (name.startswith("message.") or name.startswith("delta.")
                or name in ("task.status", "agent.status")):
            return False
        return in_scope(ev, self.session_id)

    def on_record(self, line):
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            return self.stop_ev.is_set()
        name = event_name(ev) or ""
        pend = pending_approvals(ev)
        if pend:
            try:
                routes = self.bot.session_routes(self.session_id)
                if routes:
                    for chat_id, thread_id, _title in routes:
                        try:
                            self.bot.on_pending(pend, chat_id, thread_id)
                        except Exception as e:  # noqa: BLE001
                            log.warning("approval route chat=%s thread=%s: %s",
                                        chat_id, thread_id, e)
                elif self.session_id is None:
                    self.bot.on_pending(pend)
            except Exception as e:  # noqa: BLE001
                log.warning("approvals: %s", e)
        if self._scoped_progress(ev):
            now = time.monotonic()
            self.last_progress = now
            self.dirty_at = self.dirty_at or now
        session_routes = getattr(self.bot, "session_routes", None)
        routes = session_routes(self.session_id) if session_routes else []
        if routes:
            for chat_id, thread_id, _title in routes:
                try:
                    self.bot.watch_event(ev, chat_id, thread_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("watch route chat=%s thread=%s: %s", chat_id, thread_id, e)
        elif self.session_id is None:
            self.bot.watch_event(ev)
        return self.stop_ev.is_set()

    def tick(self):
        if self.stop_ev.is_set():
            return True
        now = time.monotonic()
        if self.last_progress is None:
            self.last_progress = now
        watchdog = now - self.last_progress > MONITOR_WATCHDOG
        # Idle recheck: a reply whose status flips to completed after the
        # turn ended produces no new scoped event, so event-driven checks
        # alone lose it. Recheck history periodically regardless.
        idle_recheck = now - self.last_check >= MONITOR_RECHECK
        if (self.dirty_at is not None and now - self.dirty_at > 1.5) or watchdog or idle_recheck:
            self.dirty_at = None
            self.last_check = now
            limit, self.resumed = (60 if self.resumed or idle_recheck else 15), False
            try:
                self.bot.check_background(self.session_id, limit)
            except AuthError:
                pass
            except Exception as e:  # noqa: BLE001
                log.warning("background check: %s", e)
            if watchdog:
                # No scoped progress for a minute: the stream may be deaf.
                # End the subscribe so run() resubscribes; the check above
                # already caught up anything said meanwhile.
                return True
        try:
            self.bot.flush_watch()
        except Exception:  # noqa: BLE001
            pass
        return False


# -- CLI: muse-cli telegram ... --------------------------------------------------------
def read_token(stdin=None, prompt=getpass.getpass):
    """The bot token from stdin (piped) or a hidden prompt; never from argv."""
    stdin = stdin or sys.stdin
    if stdin.isatty():
        return prompt("请输入 @BotFather 提供的机器人令牌（输入时隐藏）：").strip()
    return stdin.readline().strip()


def pair(api, code, timeout=600, out=print, sleep=time.sleep):
    """Wait for '/start CODE' sent to the bot; return the sender's user id or None."""
    offset = None
    try:   # skip anything sent before the code was printed
        old = api.call("getUpdates", offset=-1, timeout=0, _http_timeout=15)
        if old:
            offset = old[-1]["update_id"] + 1
    except Exception:  # noqa: BLE001
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ups = api.call("getUpdates", offset=offset, timeout=20, allowed_updates=["message"],
                           _http_timeout=30)
        except (TelegramError, ConnectionError) as e:
            out(f"（Telegram 请求失败，正在重试：{e}）")
            sleep(3)
            continue
        for u in ups or []:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            # Accept the code anywhere as its own word ("/start CODE", just "CODE",
            # or a paste that also carries the t.me link), private chats only.
            words = (m.get("text") or "").split()
            if (m.get("chat") or {}).get("type", "private") == "private" and code in words:
                uid = m["from"]["id"]
                try:
                    api.call("sendMessage", chat_id=m["chat"]["id"],
                             **_thread_params(resolve_private_topic_thread_id(m)),
                             text="✅ 已与 Muse 配对，现在可以给机器人发消息了。")
                    api.call("getUpdates", offset=offset, timeout=0, _http_timeout=15)
                except Exception:  # noqa: BLE001
                    pass
                return uid
    return None


def cmd_tg_setup(args, stdin=None, api_factory=TelegramAPI, pair_fn=pair):
    backend.ensure_config_dir()
    path = config_path()
    conf = read_json(path)
    token = read_token(stdin)
    if not token:
        if not conf.get("token"):
            print("未提供令牌。请在提示时粘贴，或通过标准输入传入。", file=sys.stderr)
            sys.exit(2)
        token = conf["token"]
        print("继续使用已保存的令牌", file=sys.stderr)
    try:
        api = api_factory(token)
        me = api.call("getMe")
    except ValueError as e:
        print(str(e), file=sys.stderr)
        sys.exit(2)
    except TelegramError as e:
        print(f"Telegram 拒绝了该令牌：{e.description}", file=sys.stderr)
        sys.exit(2)
    print(f"机器人：@{me.get('username')} ({me.get('first_name')})")
    same_bot = conf.get("token") == token
    allowed = set(int(x) for x in (conf.get("allowed_user_ids") or [])) if same_bot else set()
    allowed |= set(args.allow or [])
    owner = conf.get("owner_id") if same_bot else None
    if args.allow and not owner:
        owner = args.allow[0]
    if not args.no_pair and not (args.allow and owner):
        code = f"{secrets.randbelow(10**6):06d}"
        print()
        print("请打开下面的机器人链接并发送配对命令：")
        print(f"  https://t.me/{me.get('username')}")
        print(f"  /start {code}")
        print(f"（最多等待 {args.pair_timeout} 秒，可按 Ctrl+C 取消）", flush=True)
        uid = pair_fn(api, code, timeout=args.pair_timeout)
        if uid is None:
            print("等待配对超时。请重新运行 setup，或用 --allow 指定 Telegram 用户 ID。",
                  file=sys.stderr)
            sys.exit(1)
        print(f"已配对 Telegram 用户 {uid}")
        allowed.add(int(uid))
        owner = owner or int(uid)
    if not owner:
        print("尚未设置所有者。请去掉 --no-pair 进行配对，或传入 --allow USER_ID。", file=sys.stderr)
        sys.exit(2)
    conf.update(token=token, owner_id=int(owner), allowed_user_ids=sorted(allowed | {int(owner)}),
                bot_username=me.get("username"))
    write_private_json(path, conf)
    try:
        api.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
    except Exception:  # noqa: BLE001
        pass
    print(f"已保存到 {path}（权限 600）")
    print("接下来可运行以下命令")
    print(f"  {backend.cli_cmd('telegram install-service')}   # 作为 systemd 服务运行")
    print(f"  {backend.cli_cmd('telegram run')}               # 在当前终端运行")


def service_name(profile):
    return "muse-telegram.service" if profile == backend.DEFAULT_PROFILE else f"muse-telegram-{profile}.service"


def service_unit(exe, profile, user_mode, home, path_env, user=None):
    """systemd unit text for `muse-cli [--profile X] telegram run`, Restart=always."""
    flag = "" if profile == backend.DEFAULT_PROFILE else f" --profile {profile}"
    service = ["[Service]", "Type=simple"]
    if not user_mode and user:
        service.append(f"User={user}")
    service += [f"ExecStart={exe}{flag} telegram run",
                "Restart=always",
                "RestartSec=5",
                f"Environment=HOME={home}",
                f"Environment=PATH={path_env}",
                "Environment=PYTHONUNBUFFERED=1",
                "Environment=MUSE_NO_UPDATE_CHECK=1"]
    lines = ["[Unit]",
             f"Description=muse-cli Telegram bridge (profile {profile})",
             "After=network-online.target",
             "Wants=network-online.target",
             "StartLimitIntervalSec=0",
             "", *service, "",
             "[Install]",
             f"WantedBy={'default.target' if user_mode else 'multi-user.target'}", ""]
    return "\n".join(lines)


def find_exe():
    exe = shutil.which("muse-cli")
    return os.path.abspath(exe or sys.argv[0])


def cmd_tg_install_service(args):
    if not os.path.exists(config_path()):
        print(f"请先运行 `{backend.cli_cmd('telegram setup')}`", file=sys.stderr)
        sys.exit(2)
    user_mode = args.user
    if not user_mode and os.geteuid() != 0 and not args.dry_run:
        print("安装系统服务需要 root 权限。也可加上 --user 安装用户服务。", file=sys.stderr)
        sys.exit(2)
    import pwd
    exe = find_exe()
    home = os.path.expanduser("~")
    path_env = ":".join(dict.fromkeys([os.path.dirname(exe), os.path.join(home, ".local", "bin"),
                                       "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin",
                                       "/sbin", "/bin"]))
    name = service_name(backend.active_profile())
    text = service_unit(exe, backend.active_profile(), user_mode, home, path_env,
                        user=pwd.getpwuid(os.getuid()).pw_name)
    unit_dir = os.path.join(home, ".config", "systemd", "user") if user_mode else "/etc/systemd/system"
    unit_path = os.path.join(unit_dir, name)
    if args.dry_run:
        print(f"# {unit_path}")
        print(text)
        return
    if shutil.which("systemctl") is None:
        print(f"找不到 systemctl，请用自己的进程管理器运行 `{exe} telegram run`。", file=sys.stderr)
        sys.exit(1)
    os.makedirs(unit_dir, exist_ok=True)
    with open(unit_path, "w") as fh:
        fh.write(text)
    os.chmod(unit_path, 0o644)
    print(f"已写入 {unit_path}")
    sc = ["systemctl"] + (["--user"] if user_mode else [])
    for cmd in (sc + ["daemon-reload"], sc + ["enable", name], sc + ["restart", name]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        print("$ " + " ".join(cmd) + ("" if r.returncode == 0 else
                                      f"  → 退出码 {r.returncode}：{r.stderr.strip()}"))
        if r.returncode != 0:
            sys.exit(1)
    if user_mode:
        print(f"运行 `loginctl enable-linger {pwd.getpwuid(os.getuid()).pw_name}` 可让服务"
              "在退出登录后继续运行。")
    print(f"查看状态：systemctl {'--user ' if user_mode else ''}status {name}")
    print(f"查看日志：journalctl {'--user ' if user_mode else ''}-u {name} -f")


def cmd_tg_status(args):
    path = config_path()
    conf = read_json(path)
    st = read_json(state_path())
    info = {"config": path, "configured": bool(conf.get("token")), "profile": backend.active_profile()}
    if os.path.exists(path):
        info["config_mode"] = oct(os.stat(path).st_mode & 0o777)
    info.update(owner_id=conf.get("owner_id"), allowed_user_ids=conf.get("allowed_user_ids"),
                bot=conf.get("bot_username"), auto_approve=st.get("auto_approve", True),
                auto_allow_once=_on_off_state(st.get("auto_allow_once", False), False),
                watch=st.get("watch", False), muse_profile=st.get("profile") or backend.active_profile(),
                private_topics=st.get("topic_settings", {
                    "configured": False, "message": "机器人尚未运行或尚未检查 Bot API 10.5 设置。"}),
                topic_chats=(st.get("topic_chats") or {}).get(
                    st.get("profile") or backend.active_profile(), {}),
                chats=(st.get("chats") or {}).get(st.get("profile") or backend.active_profile()))
    if conf.get("token") and not args.offline:
        try:
            me = TelegramAPI(conf["token"]).call("getMe", _http_timeout=15)
            info["bot"] = "@" + me["username"]
            info["topic_capabilities"] = {
                "has_topics_enabled": me.get("has_topics_enabled"),
                "has_topic_sidebar": me.get("has_topic_sidebar"),
                "allows_users_to_create_topics": me.get("allows_users_to_create_topics"),
            }
            info["token_ok"] = True
        except Exception as e:  # noqa: BLE001
            info["token_ok"] = False
            info["token_error"] = str(e)
    name = service_name(backend.active_profile())
    info["service"] = {"unit": name, "state": "not installed"}
    if shutil.which("systemctl"):
        for mode in ([], ["--user"]):
            r = subprocess.run(["systemctl", *mode, "is-active", name], capture_output=True, text=True)
            state = r.stdout.strip()
            if r.returncode == 0 or state in ("activating", "failed", "deactivating"):
                info["service"] = {"unit": name, "scope": "user" if mode else "system", "state": state}
                break
    backend.out(info)


def cmd_tg_run(args):
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("curl_cffi", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    conf = read_json(config_path())
    if not conf.get("token"):
        print(f"尚未配置，请运行 `{backend.cli_cmd('telegram setup')}`", file=sys.stderr)
        sys.exit(2)
    bot = Bot(TelegramAPI(conf["token"]))
    try:
        bot.run()
    except KeyboardInterrupt:
        pass
    finally:
        bot.stopping = True
        bot.stop_monitors()


def add_telegram_parser(sub):
    p = sub.add_parser("telegram", help="配置和运行连接 Muse 的 Telegram 机器人")
    t = p.add_subparsers(dest="op", required=True)
    q = t.add_parser("setup", help="保存机器人令牌并配对 Telegram 账号",
                     description="通过标准输入或隐藏提示读取 @BotFather 令牌。"
                                 "验证成功后会显示配对码，请向机器人发送 /start 配对码。"
                                 "配置将写入当前配置目录下的 telegram.json"
                                 "（权限 600）。")
    q.add_argument("--allow", type=int, action="append", metavar="USER_ID",
                   help="允许指定的 Telegram 用户 ID（可重复传入）。"
                        "尚无所有者时，第一个用户将成为所有者，并跳过配对。")
    q.add_argument("--no-pair", action="store_true", help="跳过 /start 配对步骤")
    q.add_argument("--pair-timeout", type=int, default=600, help="等待配对命令的秒数")
    q.set_defaults(fn=cmd_tg_setup)
    q = t.add_parser("run", help="在前台运行机器人")
    q.add_argument("-v", "--verbose", action="store_true")
    q.set_defaults(fn=cmd_tg_run)
    q = t.add_parser("install-service", help="安装并启用 systemd 服务（Restart=always）")
    q.add_argument("--user", action="store_true", help="安装当前用户的 systemd 服务")
    q.add_argument("--dry-run", action="store_true", help="仅打印服务单元内容")
    q.set_defaults(fn=cmd_tg_install_service)
    q = t.add_parser("status", help="查看配置、允许的用户、令牌检查结果和服务状态")
    q.add_argument("--offline", action="store_true", help="跳过 Telegram 令牌检查")
    q.set_defaults(fn=cmd_tg_status)
