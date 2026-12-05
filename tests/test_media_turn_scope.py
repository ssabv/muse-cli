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
    assert bot.claim_media(OWNER, None, 8404, ZIP, turn_seq=8463) is True   # other turn untouched
