"""Offline tests for Telegram API scheduling and flood-control semantics."""
import concurrent.futures
import threading
import time

import pytest

from muse_cli.telegram.throttle import SynchronousThrottler, ThrottleWaitExceeded, classify_error
from muse_cli.telegram.tgapi import TelegramError


def _wait_for(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_per_chat_requests_serialize_while_other_chats_run_in_parallel():
    throttler = SynchronousThrottler()
    first_entered, release_first = threading.Event(), threading.Event()
    same_chat_entered, other_chat_entered = threading.Event(), threading.Event()

    def first():
        first_entered.set()
        assert release_first.wait(2)
        return "first"

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        one = pool.submit(throttler.execute, 1, first)
        assert first_entered.wait(1)
        two = pool.submit(throttler.execute, 1, lambda: same_chat_entered.set() or "same")
        three = pool.submit(throttler.execute, 2, lambda: other_chat_entered.set() or "other")
        assert other_chat_entered.wait(1)
        assert not same_chat_entered.wait(0.05)
        release_first.set()
        assert one.result(1) == "first"
        assert two.result(1) == "same"
        assert three.result(1) == "other"


def test_replaceable_queued_requests_coalesce_to_latest_payload():
    throttler = SynchronousThrottler()
    first_entered, release_first = threading.Event(), threading.Event()
    calls = []

    def first():
        first_entered.set()
        assert release_first.wait(2)
        calls.append("first")
        return "first"

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        active = pool.submit(throttler.execute, 10, first)
        assert first_entered.wait(1)
        older = pool.submit(throttler.execute, 10, lambda: calls.append("old") or "old",
                            replaceable=True, replace_key="preview")
        assert _wait_for(lambda: len(throttler._lanes["10"].queue) == 1)
        latest = pool.submit(throttler.execute, 10, lambda: calls.append("latest") or "latest",
                             replaceable=True, replace_key="preview")
        assert _wait_for(lambda: len(throttler._lanes["10"].queue[0].waiters) == 2)
        release_first.set()
        assert active.result(1) == "first"
        assert older.result(1) == latest.result(1) == "latest"

    assert calls == ["first", "latest"]


def test_retry_after_closes_global_gate_for_other_chats_and_retries():
    now = [0.0]
    waits = []
    throttler = None
    nested = [False]
    other_result = []

    def sleep(seconds):
        waits.append(seconds)
        if not nested[0]:
            nested[0] = True
            other_result.append(throttler.execute(2, lambda: "other"))
        now[0] += seconds

    throttler = SynchronousThrottler(clock=lambda: now[0], sleep=sleep, max_wait=20)
    attempts = []

    def limited():
        attempts.append(now[0])
        if len(attempts) == 1:
            raise TelegramError("sendMessage", 429, "Too Many Requests", retry_after=3)
        return "sent"

    assert throttler.execute(1, limited) == "sent"
    assert other_result == ["other"]
    assert waits == [3, 3]
    assert attempts == [0.0, 6.0]


def test_retry_after_over_maximum_wait_raises_to_caller():
    now = [0.0]
    throttler = SynchronousThrottler(clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                                     max_wait=4)

    def limited():
        raise TelegramError("sendMessage", 429, "Too Many Requests", retry_after=5)

    with pytest.raises(ThrottleWaitExceeded):
        throttler.execute(1, limited)


def test_retryable_send_failure_is_retried_at_most_twice():
    now = [0.0]
    throttler = SynchronousThrottler(
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    attempts = []

    def unavailable():
        attempts.append(1)
        raise TelegramError("sendMessage", 503, "temporary")

    with pytest.raises(TelegramError):
        throttler.execute(1, unavailable)
    assert len(attempts) == 3


def test_transport_errors_are_classified_for_retry_policy():
    assert classify_error(TelegramError("sendMessage", 429, "flood", retry_after=1)) == "rate_limit"
    assert classify_error(TelegramError("sendMessage", "429", "flood", retry_after=1)) == "rate_limit"
    assert classify_error(TelegramError("sendMessage", 400,
                                        "Bad Request: can't parse entities")) == "parse_error"
    assert classify_error(TelegramError("sendMessage", 503, "temporary")) == "retryable"
    assert classify_error(TelegramError("sendMessage", 403, "Forbidden")) == "terminal"
    assert classify_error(ConnectionError("offline")) == "retryable"