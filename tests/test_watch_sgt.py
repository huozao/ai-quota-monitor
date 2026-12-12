import pytest

from quota_monitor.app import _reset_note, build_quota_card


@pytest.mark.parametrize("text, date, expected", [
    ("Reset lands by 8pm PST. Enjoy.", "12-11", "最迟 12/12 12:00"),
    ("Reset at 8:30 PM PT", "07-01", "07/02 11:30"),
    ("Reset tomorrow at 12am Pacific Time", "07-01", "07/02 15:00"),
    ("Reset around 12:00 PDT", "07-01", "约 07/02 03:00"),
    ("Reset at 1:30am PT", "11-01", ""),
    ("Reset at 8pm", "12-11", ""),
    ("Meeting at 8pm PST. Reset landed.", "12-11", ""),
])
def test_reset_clock(text, date, expected):
    note = _reset_note({"text": text, "posted_at": f"2026-{date}T19:11:00Z"})
    assert note == (f"新加坡时间：{expected} 重置" if expected else "")


def test_quoted_reset_keeps_original_date_and_translation():
    post = {"text": "Reset landed.", "text_zh": "已重置", "posted_at": "2026-12-13T20:00:00Z",
            "quoted_post": {"text": "Reset lands by 8pm PST.", "posted_at": "2026-12-11T19:11:00Z"}}
    card = build_quota_card({"provider": "x-example", "fields": {"posts": [post]}})
    assert card["posts"][0]["text_zh"] == "已重置 【引用帖 · 新加坡时间：最迟 12/12 12:00 重置】"
    assert post["text_zh"] == "已重置"
