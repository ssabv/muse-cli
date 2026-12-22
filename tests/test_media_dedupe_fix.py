"""重复发文件修复回归测试（0.6.1+zh.22）。

根因：去重键含后台巡检按历史窗口现推的 turn_seq，窗口大小变化键就变；
同一文件 sandbox:// 与 /media/raw/ 两种路径不去重；上传超时释放 claim 后
巡检重发；无单实例锁。
"""
import pytest

from muse_cli.cli import event_resources
from muse_cli.telegram import tgbot
from muse_cli.telegram.tgapi import TelegramError
from test_telegram import FakeTelegram, Server

OWNER = 1001
TOKEN = "123456789:AAEtesttokenfortests0123456789abcd"
ZIP = {"path": "sandbox://workspace/your_files/a.zip", "kind": "document",
       "name": "a.zip", "byte_len": 100}
RAW = {"path": "https://vm.metaaivm.com/media/raw/workspace/your_files/a.zip",
       "kind": "document", "name": "a.zip", "byte_len": 100}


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


def test_window_change_does_not_change_claim(bot):
    # 大窗口：巡检看到 user 90、文件 seq 100，hint=90
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=90) is True
    bot.complete_media(OWNER, None, 100, ZIP, turn_seq=90)
    # 小窗口：user 被挤出，hint 退化为 seq 本身；同一文件不得再 claim
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=100) is False
    # 同一轮第二次引用 seq 110，小窗口 hint 未知：仍是同一文件
    assert bot.claim_media(OWNER, None, 110, ZIP, turn_seq=110) is False
    assert bot.media_sent(OWNER, None, 110, ZIP, turn_seq=110) is True
    # 下一轮重建同名文件：user 190 在窗口内，hint=190，必须能再发
    assert bot.claim_media(OWNER, None, 200, ZIP, turn_seq=190) is True


def test_live_and_history_views_dedupe(bot):
    # live 只知 turn，history 只知 seq+hint，同一文件只 claim 一次
    assert bot.claim_media(OWNER, None, None, ZIP, turn_seq=90) is True
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=90) is False
    assert bot.claim_media(OWNER, None, 100, RAW, turn_seq=100) is False


def test_dual_path_spellings_one_resource():
    ev = {"seq": 100, "event_name": "message.assistant", "payload": {
        "display_text": "好了 [a.zip](sandbox://workspace/your_files/a.zip)",
        "resources": [dict(RAW)]}}
    res = event_resources(ev)
    assert len(res) == 1
    assert res[0]["byte_len"] == 100


def test_media_from_events_dual_spelling_and_rebuild():
    def ev(seq, name, r=None):
        e = {"seq": seq, "event_name": name, "payload": {"display_text": "x"}}
        if r:
            e["payload"]["resources"] = [r]
        return e
    evs = [ev(90, "message.user"), ev(100, "message.assistant", ZIP),
           ev(110, "message.assistant", RAW),          # 同轮第二引用：去重
           ev(190, "message.user"), ev(200, "message.assistant", ZIP)]  # 重建：保留
    got = tgbot.media_from_events(evs)
    assert [seq for seq, _ in got] == [100, 200]


def _send_with_failure(bot, error):
    bot.muse.download = lambda r: b"x" * 100
    def boom(*a, **kw):
        raise error
    bot.api.send_file = boom
    return bot.send_media(OWNER, None, 100, dict(ZIP), turn_seq=90)


def test_upload_timeout_does_not_resend(bot):
    _send_with_failure(bot, TimeoutError("timed out"))
    # claim 保留：巡检再看到同一文件不会重发
    assert bot.media_claimed(OWNER, None, 100, ZIP, turn_seq=100) is True
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=100) is False
    assert bot.media_sent(OWNER, None, 100, ZIP, turn_seq=100) is True


def test_connection_drop_does_not_resend(bot):
    _send_with_failure(bot, ConnectionError("dropped"))
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=100) is False


def test_definite_4xx_rejection_is_retryable(bot):
    _send_with_failure(bot, TelegramError("sendDocument", 400, "Bad Request: file invalid"))
    assert bot.media_claimed(OWNER, None, 100, ZIP, turn_seq=100) is False
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=100) is True


def test_claim_marks_ledger_chunk_immediately(bot):
    assert bot.claim_media(OWNER, None, 100, ZIP, turn_seq=90) is True
    assert bot.ledger_sent(None, 100, chat_id=OWNER,
                           chunk="media:/media/raw/workspace/your_files/a.zip") is True


def test_single_instance_lock(bot, home):
    bot.acquire_instance_lock()
    other = tgbot.Bot(FakeTelegram(), muse=tgbot.Muse(connector=Server().connect),
                      sync=True)
    with pytest.raises(SystemExit):
        other.acquire_instance_lock()


def test_409_stops_polling(bot):
    def conflict(method, **params):
        raise TelegramError(method, 409, "Conflict: terminated by other getUpdates")
    bot.api.call = conflict
    offset, hint = bot.poll_once(7)
    assert (offset, hint) == (7, 0)
    assert bot.stopping is True
