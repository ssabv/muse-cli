"""A file Muse rebuilt under the same name is a new file: send it again.

The media ledger used to key on (chat, session, path) so the live delta and the
end-of-turn history copy of ONE file dedupe together. Muse reusing a file name
in a later turn hit that key and was dropped silently (123pan-strm-ttd-fixed.zip).
"""
import types

import pytest

from muse_cli.telegram import tgbot
from test_telegram import FakeTelegram, Server

OWNER = 1001
TOKEN = "123456:" + "A" * 35
ZIP = {"path": "sandbox://workspace/your_files/123pan-strm-ttd-fixed.zip",
       "kind": "document", "name": "123pan-strm-ttd-fixed.zip", "byte_len": 221375}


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


def _turn(bot):
    turn = tgbot.Turn(bot, OWNER, None, "Main")
    turn.user_seq = 1
    bot.inflight_turns.append(turn)
    return turn


@pytest.fixture
def bot(home):
    return tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=Server().connect), sync=True)


def test_the_two_views_of_one_file_still_dedupe(bot):
    assert bot.claim_media(OWNER, None, 8404, ZIP, turn_seq=8329) is True
    # the end-of-turn history copy carries a different seq, same turn
    assert bot.claim_media(OWNER, None, 8406, ZIP, turn_seq=8329) is False


def test_a_rebuilt_file_with_the_same_name_goes_out_next_turn(bot):
    bot.claim_media(OWNER, None, 8404, ZIP, turn_seq=8329)
    assert bot.media_sent(OWNER, None, 8464, ZIP, turn_seq=8463) is False
    assert bot.claim_media(OWNER, None, 8464, ZIP, turn_seq=8463) is True


def test_a_released_claim_is_retryable_within_its_turn(bot):
    bot.claim_media(OWNER, None, 8404, ZIP, turn_seq=8329)
    bot.release_media(OWNER, None, 8404, ZIP, turn_seq=8329)
    assert bot.claim_media(OWNER, None, 8404, ZIP, turn_seq=8329) is True
    # other turn untouched (its own seq: one seq is one message occurrence)
    assert bot.claim_media(OWNER, None, 8464, ZIP, turn_seq=8463) is True


def test_three_concurrent_turns_send_the_file_once(bot):
    """The 3-file bug: three turns saw seq 8517 at turn end and each sent it,
    because the claim was keyed on the turn that noticed it."""
    r = {"path": "sandbox://workspace/your_files/123pan-strm-ttd-fixed.zip",
         "kind": "document", "name": "x.zip", "byte_len": 232244}
    for seq in (8500, 8503, 8506):
        bot.remember_user_seq(None, seq)
    assert bot.media_turn_of(None, 8517) == 8506          # one owner for the file

    claims = [bot.claim_media(OWNER, None, 8517, r, turn_seq=bot.media_turn_of(None, 8517))
              for _ in range(3)]
    assert claims == [True, False, False]


def test_a_file_before_any_user_seq_falls_back_to_itself(bot):
    assert bot.media_turn_of(None, 12) == 12
    assert bot.media_turn_of(None, 12, fallback=99) == 99


def test_the_owner_turn_moves_when_the_user_speaks_again(bot):
    r = {"path": "sandbox://workspace/your_files/build.zip", "kind": "document",
         "name": "build.zip", "byte_len": 10}
    bot.remember_user_seq(None, 100)
    bot.remember_user_seq(None, 200)
    assert bot.claim_media(OWNER, None, 150, r, turn_seq=bot.media_turn_of(None, 150)) is True
    assert bot.claim_media(OWNER, None, 250, r, turn_seq=bot.media_turn_of(None, 250)) is True


def test_widget_marker_never_reaches_the_chat(bot):
    """Muse's [[hatch_widget:...]] is a button placeholder, not text."""
    marker = "[[hatch_widget:widget-7660d4a1-5f37-4ba4-85f2-e40a8bbf0570]]"
    bot.send_live_reply(_turn(bot), "seq:1", "要点哪个？\n\n" + marker, {"chat_event_seq": 1})
    texts = [p.get("text") for p in bot.api.sent("sendMessage")]
    body = [t for t in texts if "要点哪个" in (t or "")]
    assert body and "hatch_widget" not in body[0]


def test_widget_marker_is_stripped_from_delivered_replies(bot):
    from muse_cli.telegram.tgbot import _delivery_replies
    out = _delivery_replies([{"seq": 1, "text": "选一个 [[hatch_widget:w1]]"}])
    assert out[0]["text"] == "选一个"
