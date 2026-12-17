"""Synchronous, per-chat Telegram API scheduling and flood control."""
# Semantics reimplemented from OpenClaw Telegram (MIT License); no upstream code copied.
import collections
import concurrent.futures
import logging
import threading
import time

log = logging.getLogger("muse_cli.telegram")

DEFAULT_MAX_WAIT = 300.0
DEFAULT_RETRIES = 2
FALLBACK_RETRY_AFTER = 1.0


class ThrottleWaitExceeded(TimeoutError):
    """The request's bounded wait budget expired before dispatch."""


def classify_error(error):
    """Return the transport category used by retry and chunk-delivery policy."""
    parse_error = getattr(error, "parse_error", False)
    if callable(parse_error):
        parse_error = parse_error()
    if parse_error:
        return "parse_error"
    code = getattr(error, "code", None)
    if code is not None:
        try:
            code = int(code)
        except (TypeError, ValueError):
            return "terminal"
        if code == 429:
            return "rate_limit"
        return "retryable" if code >= 500 else "terminal"
    if isinstance(error, (ConnectionError, concurrent.futures.TimeoutError)):
        return "retryable"
    return "terminal"


class _Waiter:
    __slots__ = ("event", "result", "error")

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None


class _Request:
    __slots__ = ("run", "replace_key", "replaceable", "retries", "retry_transient",
                 "enqueued", "waiters")

    def __init__(self, run, replace_key, replaceable, retries, retry_transient, enqueued,
                 waiter):
        self.run = run
        self.replace_key = replace_key
        self.replaceable = replaceable
        self.retries = retries
        self.retry_transient = retry_transient
        self.enqueued = enqueued
        self.waiters = [waiter]


class _Lane:
    __slots__ = ("queue", "running")

    def __init__(self):
        self.queue = collections.deque()
        self.running = False


class SynchronousThrottler:
    """Run requests inline while serializing each chat and gating global 429s.

    A caller that finds an idle lane drains it itself; callers in other threads
    enqueue and wait. This keeps the bot's synchronous and test call paths
    intact while allowing distinct chat lanes to progress concurrently.
    """

    def __init__(self, *, max_wait=DEFAULT_MAX_WAIT, retries=DEFAULT_RETRIES,
                 clock=time.monotonic, sleep=time.sleep):
        self.max_wait = max(0.0, float(max_wait))
        self.retries = max(0, int(retries))
        self.clock = clock
        self.sleep = sleep
        self._lock = threading.RLock()
        self._lanes = {}
        self._blocked_until = 0.0
        self._local = threading.local()

    @staticmethod
    def _lane_key(chat_id):
        return "<no-chat>" if chat_id is None else str(chat_id)

    def execute(self, chat_id, run, *, replaceable=False, replace_key=None, retries=None,
                retry_transient=True):
        """Schedule RUN and return its result, or raise its failure to caller."""
        lane_key = self._lane_key(chat_id)
        now = self.clock()
        active = getattr(self._local, "active", set())
        if lane_key in active:
            # A callback may synchronously re-enter the API. Inline it rather
            # than queueing behind the current request and deadlocking itself.
            return self._run_with_retries(
                run, now, self.retries if retries is None else retries, retry_transient)

        waiter = _Waiter()
        with self._lock:
            lane = self._lanes.setdefault(lane_key, _Lane())
            request = None
            if replaceable and replace_key is not None:
                for queued in reversed(lane.queue):
                    if queued.replaceable and queued.replace_key == replace_key:
                        request = queued
                        request.run = run
                        request.retries = self.retries if retries is None else max(0, int(retries))
                        request.retry_transient = bool(retry_transient)
                        request.waiters.append(waiter)
                        break
            if request is None:
                request = _Request(run, replace_key, replaceable,
                                   self.retries if retries is None else max(0, int(retries)),
                                   bool(retry_transient), now, waiter)
                lane.queue.append(request)
            runner = not lane.running
            if runner:
                lane.running = True

        if runner:
            self._drain(lane_key, lane)
        else:
            waiter.event.wait()
        if waiter.error is not None:
            raise waiter.error
        return waiter.result

    def _drain(self, lane_key, lane):
        active = getattr(self._local, "active", set())
        self._local.active = active | {lane_key}
        try:
            while True:
                with self._lock:
                    if not lane.queue:
                        lane.running = False
                        if self._lanes.get(lane_key) is lane:
                            del self._lanes[lane_key]
                        return
                    request = lane.queue.popleft()
                try:
                    result = self._run_with_retries(request.run, request.enqueued,
                                                    request.retries, request.retry_transient)
                except BaseException as error:  # settle all coalesced callers
                    for waiter in request.waiters:
                        waiter.error = error
                        waiter.event.set()
                else:
                    for waiter in request.waiters:
                        waiter.result = result
                        waiter.event.set()
        finally:
            self._local.active = active
            with self._lock:
                if self._lanes.get(lane_key) is lane:
                    if lane.queue:
                        lane.running = False
                        # A request may have arrived as the drain was unwinding.
                        lane.running = True
                        restart = True
                    else:
                        del self._lanes[lane_key]
                        restart = False
                else:
                    restart = False
            if restart:
                self._drain(lane_key, lane)

    def _wait_for_gate(self, started):
        while True:
            with self._lock:
                wait = self._blocked_until - self.clock()
            if wait <= 0:
                if self.clock() - started > self.max_wait:
                    raise ThrottleWaitExceeded(
                        f"Telegram request exceeded its {self.max_wait:g}s wait budget")
                return
            elapsed = self.clock() - started
            if elapsed + wait > self.max_wait:
                log.warning("Telegram throttler wait exceeds %.1fs budget; raising to caller",
                            self.max_wait)
                raise ThrottleWaitExceeded(
                    f"Telegram retry_after wait ({wait:.1f}s) exceeds {self.max_wait:g}s budget")
            log.info("Telegram throttler waiting %.1fs for global retry_after", wait)
            self.sleep(wait)

    def _close_gate(self, error):
        try:
            retry_after = float(getattr(error, "retry_after", None) or 0)
        except (TypeError, ValueError):
            retry_after = 0
        wait = retry_after if retry_after > 0 else FALLBACK_RETRY_AFTER
        with self._lock:
            self._blocked_until = max(self._blocked_until, self.clock() + wait)
            remaining = max(0.0, self._blocked_until - self.clock())
        log.info("Telegram rate limit: all chats wait %.1fs (retry_after=%s)",
                 remaining, getattr(error, "retry_after", None))

    def _run_with_retries(self, run, started, retries, retry_transient=True):
        retry = 0
        while True:
            self._wait_for_gate(started)
            try:
                return run()
            except Exception as error:
                category = classify_error(error)
                if category == "rate_limit":
                    self._close_gate(error)
                    if retry < retries:
                        retry += 1
                        continue
                    log.warning("Telegram request failed after %d rate-limit retries: %s",
                                retry, error)
                    raise
                # Retry definite server errors and connection failures, but do
                # not replay a caller whose HTTP worker simply timed out: its
                # send may already have reached Telegram.
                if (retry_transient and category == "retryable"
                        and not isinstance(error, TimeoutError)
                        and retry < retries):
                    retry += 1
                    delay = min(0.25 * (2 ** (retry - 1)), 2.0)
                    if self.clock() - started + delay > self.max_wait:
                        raise ThrottleWaitExceeded(
                            f"Telegram retry exceeded its {self.max_wait:g}s wait budget") from error
                    log.info("Telegram throttler retry %d/%d after %s", retry, retries, category)
                    self.sleep(delay)
                    continue
                log.warning("Telegram request failed (%s): %s", category, error)
                raise