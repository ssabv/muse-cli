"""Minimal Telegram Bot API client and message formatting for the bridge.

Talks to https://api.telegram.org directly with curl_cffi (already a
dependency): no bot framework. The token is part of every URL, so URLs and
raw transport errors are never logged or raised as-is; `_redact` strips it.
"""
import html
import json
import os
import re
import threading
import time
import uuid

from .throttle import SynchronousThrottler, classify_error

API = "https://api.telegram.org"
TEXT_LIMIT = 4096       # Telegram's hard limit per message
CHUNK = 3800            # what we put in one message (room for markup)
CAPTION_LIMIT = 1024
UPLOAD_LIMIT = 49 * 1024 * 1024    # bots may send up to 50 MB
DOWNLOAD_LIMIT = 20 * 1024 * 1024  # bots may fetch up to 20 MB
PHOTO_LIMIT = 10 * 1024 * 1024     # sendPhoto takes photos up to 10 MB
SEND_METHODS = {"document": "sendDocument", "photo": "sendPhoto", "video": "sendVideo",
                "audio": "sendAudio", "voice": "sendVoice"}
_POST_GRACE = 10           # slack past the HTTP timeout for a pooled worker to return


class TelegramError(RuntimeError):
    def __init__(self, method, code, description, retry_after=None):
        super().__init__(f"telegram {method}: {code} {description}")
        self.method = method
        self.code = code
        self.description = description or ""
        self.retry_after = retry_after

    @property
    def parse_error(self):
        d = self.description.lower()
        return self.code == 400 and ("can't parse" in d or "parse entities" in d
                                     or "unsupported start tag" in d)

    @property
    def not_modified(self):
        return "message is not modified" in self.description.lower()


class TelegramAPI:
    """Bot API over HTTPS. `call(method, **params)` returns the `result`."""

    def __init__(self, token, base=API, session=None):
        if not token or not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token.strip()):
            raise ValueError("机器人令牌格式无效，应为数字 ID、冒号和令牌正文。")
        self.token = token.strip()
        self.base = base
        self._injected = session          # tests inject a fake session
        self._local = threading.local()   # real calls: one curl session per thread
        # All Bot API calls run on a few long-lived threads: curl_cffi keeps
        # one curl handle (with its warm TLS connection) per thread, so a call
        # from a fresh worker thread would otherwise pay a new TLS handshake
        # (measured 0.3-1.6 s vs ~0.1 s on a warm connection).
        self._pool = None
        self._pool_lock = threading.Lock()
        self._pool_threads = set()
        self.throttler = SynchronousThrottler()

    def __repr__(self):
        return "TelegramAPI(token=<redacted>)"

    def _redact(self, text):
        return str(text).replace(self.token, "<token>")

    def _http(self):
        # A curl_cffi Session is NOT thread-safe: sharing one across the
        # poller, the status-edit ticker and turn threads hung every call
        # (0.5.6: getUpdates and editMessageText stuck in curl perform for
        # minutes). Each thread gets its own session (and warm connection).
        if self._injected is not None:
            return self._injected
        sess = getattr(self._local, "session", None)
        if sess is None:
            from curl_cffi import requests as rq
            sess = self._local.session = rq.Session()
        return sess

    def _post(self, method, timeout, **kw):
        if self._injected is not None or method == "getUpdates" or \
                threading.current_thread().ident in self._pool_threads:
            return self._post_now(method, timeout, **kw)
        with self._pool_lock:
            if self._pool is None:
                from concurrent.futures import ThreadPoolExecutor
                self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tg-http",
                                                initializer=self._register_thread)
        # Bounded: a hung worker cannot hold the caller past the HTTP
        # timeout plus scheduling grace (raises TimeoutError).
        return self._pool.submit(self._post_now, method, timeout, **kw).result(
            timeout=timeout + _POST_GRACE)

    def _register_thread(self):
        self._pool_threads.add(threading.current_thread().ident)

    def _post_now(self, method, timeout, **kw):
        url = f"{self.base}/bot{self.token}/{method}"
        try:
            r = self._http().post(url, timeout=timeout, **kw)
        except Exception as e:  # noqa: BLE001 - network; never leak the URL
            raise ConnectionError(f"telegram {method}: {self._redact(e)}") from None
        try:
            d = r.json()
        except ValueError:
            raise TelegramError(method, r.status_code, self._redact(r.text[:200])) from None
        if not d.get("ok"):
            params = d.get("parameters") or {}
            raise TelegramError(method, d.get("error_code") or r.status_code,
                                self._redact(d.get("description") or ""), params.get("retry_after"))
        return d.get("result")

    def _call_now(self, method, timeout, params):
        params = {k: v for k, v in params.items() if v is not None}
        for k, v in list(params.items()):
            if isinstance(v, (dict, list)):
                params[k] = json.dumps(v, ensure_ascii=False)
        return self._post(method, timeout, data=params)

    def call(self, method, _http_timeout=40, _retries=2, _replaceable=False,
             _replaceable_key=None, **params):
        """POST one Bot API method through the per-chat/global throttler."""
        chat_id = params.get("chat_id")
        return self.throttler.execute(
            chat_id, lambda: self._call_now(method, _http_timeout, params),
            replaceable=_replaceable, replace_key=_replaceable_key, retries=_retries)

    def call_replaceable(self, method, replace_key=None, **params):
        """Schedule an obsolete preview update that may coalesce while queued."""
        return self.call(method, _replaceable=True, _replaceable_key=replace_key, **params)

    def get_me(self, **params):
        """Return getMe's complete BotFullInfo payload without filtering new fields."""
        return self.call("getMe", **params)

    def set_my_settings(self, *, has_topics_enabled=None, allows_users_to_create_topics=None,
                        has_topic_sidebar=None, can_read_all_group_messages=None, **params):
        settings = {
            "has_topics_enabled": has_topics_enabled,
            "allows_users_to_create_topics": allows_users_to_create_topics,
            "has_topic_sidebar": has_topic_sidebar,
            "can_read_all_group_messages": can_read_all_group_messages,
        }
        settings.update(params)
        return self.call("setMySettings", **settings)

    def send_message(self, chat_id, text, *, message_thread_id=None, **params):
        return self.call("sendMessage", chat_id=chat_id, text=text,
                         message_thread_id=message_thread_id, **params)

    def send_chat_action(self, chat_id, action, *, message_thread_id=None, **params):
        return self.call("sendChatAction", chat_id=chat_id, action=action,
                         message_thread_id=message_thread_id, **params)

    def send_message_draft(self, chat_id, draft_id, text, *, message_thread_id=None, **params):
        return self.call("sendMessageDraft", chat_id=chat_id, draft_id=draft_id, text=text,
                         message_thread_id=message_thread_id, **params)

    def send_photo(self, chat_id, photo, *, message_thread_id=None, **params):
        return self.send_file(chat_id, getattr(photo, "name", "photo"), photo, kind="photo",
                              message_thread_id=message_thread_id, **params)

    def send_document(self, chat_id, document, *, message_thread_id=None, **params):
        return self.send_file(chat_id, getattr(document, "name", "document"), document,
                              kind="document", message_thread_id=message_thread_id, **params)

    def send_voice(self, chat_id, voice, *, message_thread_id=None, **params):
        return self.send_file(chat_id, getattr(voice, "name", "voice.ogg"), voice,
                              kind="voice", message_thread_id=message_thread_id, **params)

    def send_audio(self, chat_id, audio, *, message_thread_id=None, **params):
        return self.send_file(chat_id, getattr(audio, "name", "audio"), audio, kind="audio",
                              message_thread_id=message_thread_id, **params)

    def send_video(self, chat_id, video, *, message_thread_id=None, **params):
        return self.send_file(chat_id, getattr(video, "name", "video"), video, kind="video",
                              message_thread_id=message_thread_id, **params)

    def send_file(self, chat_id, filename, data, caption=None, kind="document",
                  message_thread_id=None, **params):
        """sendDocument / sendPhoto / sendVideo / sendAudio / sendVoice as multipart."""
        method = SEND_METHODS[kind]
        fields = {"chat_id": chat_id, "caption": (caption or "")[:CAPTION_LIMIT] or None,
                  "message_thread_id": message_thread_id, **params}
        body, ctype = multipart({k: v for k, v in fields.items() if v is not None},
                                kind, filename, data)
        return self.throttler.execute(
            ("upload", chat_id),
            lambda: self._post(method, 120, data=body, headers={"Content-Type": ctype}),
            retry_transient=False,
        )

    def download(self, file_id, limit=DOWNLOAD_LIMIT):
        """Bytes of a file the user sent (getFile, then the file URL)."""
        f = self.call("getFile", file_id=file_id)
        if (f.get("file_size") or 0) > limit:
            raise ValueError(f"文件大小为 {f['file_size']} 字节，机器人最多可下载 {limit} 字节。")
        url = f"{self.base}/file/bot{self.token}/{f['file_path']}"
        try:
            r = self._http().get(url, timeout=120)
        except Exception as e:  # noqa: BLE001
            raise ConnectionError(f"telegram file download: {self._redact(e)}") from None
        if r.status_code != 200:
            raise TelegramError("file", r.status_code, "下载失败")
        return r.content, f.get("file_path")


def _ctype(filename):
    import mimetypes
    mimetypes.add_type("image/webp", ".webp")
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def multipart(fields, file_field, filename, data):
    boundary = "----muse" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                      f"{v}\r\n").encode())
    safe = re.sub(r'[\r\n"]', "_", filename) or "file"
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                  f'filename="{safe}"\r\nContent-Type: {_ctype(filename)}\r\n\r\n').encode()
                 + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# -- formatting -----------------------------------------------------------------
_FENCE_RE = re.compile(r"```([A-Za-z0-9_+.-]*)\n?(.*?)```", re.S)
_INLINE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")


def esc(text):
    return html.escape(str(text), quote=False)


def md_to_html(text):
    """Muse's Markdown -> Telegram HTML: code fences, `code`, **bold**, links.

    Anything else is escaped as plain text, so the result always parses
    unless a fence is cut in half (callers fall back to plain text then).
    """
    out, pos = [], 0
    for m in _FENCE_RE.finditer(text):
        out.append(_inline(text[pos:m.start()]))
        lang, code = m.group(1), m.group(2)
        cls = f' class="language-{esc(lang)}"' if lang else ""
        out.append(f"<pre><code{cls}>{esc(code.rstrip())}</code></pre>")
        pos = m.end()
    out.append(_inline(text[pos:]))
    return "".join(out)


def _inline(text):
    stash = []

    def keep(s):
        stash.append(s)
        return f"\x00{len(stash) - 1}\x00"
    t = _INLINE_RE.sub(lambda m: keep(f"<code>{esc(m.group(1))}</code>"), text)
    t = _LINK_RE.sub(lambda m: keep(f'<a href="{html.escape(m.group(2))}">{esc(m.group(1))}</a>'), t)
    t = esc(t)
    t = _BOLD_RE.sub(lambda m: f"<b>{m.group(1)}</b>", t)
    t = re.sub(r"^#{1,6} +(.+)$", r"<b>\1</b>", t, flags=re.M)
    return re.sub("\x00(\\d+)\x00", lambda m: stash[int(m.group(1))], t)


def split_text(text, limit=CHUNK):
    """Split into pieces <= limit, preferring paragraph, then line, then word breaks.
    A ``` fence cut by a split is closed and reopened so each piece renders."""
    text = text or ""
    pieces = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 3:
            cut = limit
        pieces.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text.strip() or not pieces:
        pieces.append(text)
    fixed, carry = [], None
    for p in pieces:
        if carry is not None:
            p = f"```{carry}\n" + p
            carry = None
        fences = re.findall(r"```([A-Za-z0-9_+.-]*)", p)
        if len(fences) % 2:
            carry = fences[-1]
            p = p + "\n```"
        fixed.append(p)
    return fixed


def longest_code_block(text):
    return max((len(m.group(2)) for m in _FENCE_RE.finditer(text or "")), default=0)


def needs_document(text, max_messages=3, max_code=3000):
    """Very long replies or big code blocks read better as an attached file."""
    return len(text or "") > max_messages * CHUNK or longest_code_block(text) > max_code


def button(text, data):
    return {"text": text[:64], "callback_data": data}


def keyboard(rows):
    return {"inline_keyboard": [r for r in rows if r]}


def doc_name(stem, text):
    ext = ".md" if ("```" in text or re.search(r"^#{1,6} |\*\*", text, re.M)) else ".txt"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-")[:40] + ext


def file_kind(name, mime=None, size=None):
    """How Telegram should get a file: photo, video, audio or document."""
    ext = os.path.splitext(name.lower())[1]
    m = (mime or "").lower()
    if m in ("image/jpeg", "image/png", "image/webp") or (not m and ext in (".jpg", ".jpeg", ".png", ".webp")):
        return "photo" if size is None or size <= PHOTO_LIMIT else "document"
    if m.startswith("video/") or (not m and ext in (".mp4", ".mov", ".m4v")):
        return "video"
    if m.startswith("audio/") or (not m and ext in (".mp3", ".m4a", ".ogg", ".oga", ".wav", ".flac")):
        return "audio"
    return "document"
