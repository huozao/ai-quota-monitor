import asyncio
import json

import pytest

from quota_monitor import app as quota_app
from quota_monitor.app import _reset_note, build_quota_card


@pytest.mark.parametrize("text, date, expected", [
    ("Reset lands by 8pm PST. Enjoy.", "12-11", "最迟 12/12 12:00"),
    ("Reset at 8:30 PM PT", "07-01", "07/02 11:30"),
    ("Reset tomorrow at 12am Pacific Time", "07-01", "07/02 15:00"),
    ("Reset around 12:00 PDT", "07-01", "约 07/02 03:00"),
    ("Reset at 1:30am PT", "11-01", ""),
    ("Reset at 2:30am PT", "03-08", ""),
    ("Reset at 8pm", "12-11", ""),
    ("Meeting at 8pm PST. Reset landed.", "12-11", ""),
    ("Resetting usage limits for everyone by 6pm PST today.", "12-11", "最迟 12/12 10:00"),
    ("Limits will reset at 5pm PT for all Plus users!", "07-01", "07/02 08:00"),
    ("Reset scheduled before 14:00 UTC.", "12-11", "早于 12/11 22:00"),
    ("Reset tomorrow at 8pm EST.", "12-11", "12/13 09:00"),
    ("Reset on Friday at 4pm PST.", "12-11", ""),
    ("Reset between 2pm PST and 4pm PST.", "12-11", ""),
    ("Reset coming tomorrow! Lands by 4pm PST.", "12-11", "最迟 12/13 08:00"),
    ("Resetting limits tomorrow. By 4pm PST.", "12-11", "最迟 12/13 08:00"),
    ("Plus reset done today. Tomorrow there is another one. Lands by 4pm PST.", "12-11", "最迟 12/13 08:00"),
    ("Plus reset done. On Friday there is another one. Lands by 4pm PST.", "12-11", ""),
    ("Reset landed. Meeting at 8pm PST.", "12-11", ""),
    ("Reset landed. Also our livestream starts at 5pm PST.", "12-11", ""),
    ("Plus reset got stuck. Landed at 4pm PST.", "12-11", ""),
    ("Resetting in two waves. Wave 1 lands by 2pm PST. Wave 2 lands by 4pm PST.", "12-11", ""),
])
def test_reset_clock(text, date, expected):
    note = _reset_note({"text": text, "posted_at": f"2026-{date}T19:11:00Z"})
    assert note == (f"新加坡时间：{expected} 重置" if expected else "")


def test_real_thsottiaux_reset_landing_tomorrow_by_4pm_pst():
    # 2026-12-19 13:41:43 SGT == 2026-12-19 05:41:43 UTC == 2026-12-18 21:41:43 PST
    # "tomorrow by 4pm PST" -> 2026-12-19 16:00 PST == 2026-12-20 08:00 SGT
    post = {
        "url": "https://x.com/thsottiaux/status/2134162240869916889",
        "posted_at": "2026-12-19T05:41:43.697000+00:00",
        "text": "OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra.",
    }
    assert _reset_note(post) == "新加坡时间：最迟 12/20 08:00 重置"


def test_real_thsottiaux_cross_sentence_tomorrow_lands_by_4pm_pst():
    # 2026-12-27 09:21:52 SGT == 2026-12-27 01:21:52 UTC == 2026-12-26 17:21:52 PST
    # Sentence 1 mentions reset; sentence 2 says Tomorrow; sentence 3 says Lands by 4pm PST.
    # Tomorrow in PST is 2026-12-27 16:00 PST == 2026-12-28 08:00 SGT.
    post = {
        "url": "https://x.com/thsottiaux/status/2136995950824673692",
        "posted_at": "2026-12-27T01:21:52.000Z",
        "text": "Plus reset got a bit stuck, but done now. Tomorrow there is another one to celebrate the holidays. Lands by 4pm PST.",
        "text_zh": "再加上重置有点卡住，但现在已经完成了。明天还有一场庆祝节日的活动。太平洋标准时间下午 4 点着陆。",
    }
    assert _reset_note(post) == "新加坡时间：最迟 12/28 08:00 重置"
    card = build_quota_card({"provider": "x-thsottiaux", "fields": {"posts": [post]}})
    assert card["posts"][0]["text_zh"].endswith("【新加坡时间：最迟 12/28 08:00 重置】")


def test_quoted_reset_keeps_original_date_and_translation():
    post = {"text": "Reset landed.", "text_zh": "已重置", "posted_at": "2026-12-13T20:00:00Z",
            "quoted_post": {"text": "Reset lands by 8pm PST.", "posted_at": "2026-12-11T19:11:00Z"}}
    card = build_quota_card({"provider": "x-example", "fields": {"posts": [post]}})
    assert card["posts"][0]["text_zh"] == "已重置 【引用帖 · 新加坡时间：最迟 12/12 12:00 重置】"
    assert post["text_zh"] == "已重置"


def test_notify_post_attaches_singapore_reset_note_for_landing_post(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_ENDPOINT", "http://127.0.0.1:18020/send")
    monkeypatch.setenv("NOTIFY_SOURCE_TOKEN", "secret-token")
    monkeypatch.setattr(quota_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(quota_app, "DB_PATH", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", tmp_path / "screenshots")

    sent: list[dict] = []

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return b'{"ok":true}'

    def fake_urlopen(req, timeout=20):
        sent.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr(quota_app.urllib.request, "urlopen", fake_urlopen)

    item = {
        "id": "2134162240869916889",
        "url": "https://x.com/thsottiaux/status/2134162240869916889",
        "posted_at": "2026-12-19T05:41:43.697000+00:00",
        "author": "@thsottiaux",
        "watch_account": "thsottiaux",
        "text": "OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra.",
        "text_zh": "好吧好吧。明天下午 4 点（太平洋标准时间）重置着陆。",
    }
    asyncio.run(quota_app._notify_post(item, None))

    assert len(sent) == 1
    seg_texts = [s.get("text", "") for s in sent[0]["segments"] if s.get("kind") == "text"]
    assert "新加坡时间：最迟 12/20 08:00 重置" in seg_texts
