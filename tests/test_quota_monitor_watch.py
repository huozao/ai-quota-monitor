"""X 观察位：帖子提取、告警闸门与去重。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from shutil import which

import pytest

from quota_monitor import app as quota_app
from quota_monitor.core import alertable_posts, is_reset_post, post_id, post_is_fresh

NOW = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)


def _post(pid: str, text: str, hours_ago: float) -> dict[str, str]:
    return {
        "url": f"https://x.com/thsottiaux/status/{pid}",
        "posted_at": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
        "text": text,
        "author": "@thsottiaux",
    }


def test_post_id_ignores_link_suffixes():
    assert post_id("/thsottiaux/status/2097174560412246215") == "2097174560412246215"
    assert post_id("https://x.com/thsottiaux/status/2097174560412246215/photo/1") == "2097174560412246215"
    assert post_id("/thsottiaux") == ""


def test_reset_keyword_match_is_case_insensitive():
    keywords = ("reset", "limit")
    assert is_reset_post("All reset for everyone. Enjoy the week.", keywords)
    assert is_reset_post("Your LIMITS are back", keywords)
    assert not is_reset_post("we are so back", keywords)


def test_stale_and_unparsable_timestamps_are_not_fresh():
    assert post_is_fresh((NOW - timedelta(hours=3)).isoformat(), NOW, 24.0)
    assert not post_is_fresh((NOW - timedelta(hours=30)).isoformat(), NOW, 24.0)
    assert not post_is_fresh("", NOW, 24.0)
    assert not post_is_fresh("just now", NOW, 24.0)


def test_alertable_posts_filters_and_orders_oldest_first():
    posts = [
        _post("3", "Global reset incoming", 1),
        _post("2", "we are so back", 2),           # 不命中关键词
        _post("1", "All reset for everyone", 5),
        _post("0", "reset last week", 200),        # 太旧
        {"url": "/thsottiaux", "posted_at": NOW.isoformat(), "text": "reset"},  # 没有 id
    ]
    picked = alertable_posts(posts, NOW, keywords=("reset",), max_age_hours=24.0)
    assert [item["url"].rsplit("/", 1)[-1] for item in picked] == ["1", "3"]


class _First:
    """locator(...).first.wait_for()：没有帖子时模拟等待超时。"""

    def __init__(self, items: list[dict[str, str]]) -> None:
        self._items = items

    async def wait_for(self, timeout: int = 0) -> None:
        if not self._items:
            raise TimeoutError("locator.wait_for: Timeout exceeded")


class _PostLocator:
    def __init__(self, items: list[dict[str, str]]) -> None:
        self._items = items

    @property
    def first(self) -> _First:
        return _First(self._items)

    async def evaluate_all(self, script: str) -> list[dict[str, str]]:
        return self._items

    async def inner_text(self, timeout: int = 0) -> str:
        return "Tibo\n@thsottiaux\nposts"


class _Mouse:
    async def move(self, x: int, y: int) -> None:
        return None


class FakeXPage:
    url = "https://x.com/thsottiaux"

    def __init__(self, items: list[dict[str, str]]) -> None:
        self._items = items
        self.mouse = _Mouse()

    async def reload(self, **kwargs: object) -> None:
        return None

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    def locator(self, selector: str) -> _PostLocator:
        return _PostLocator(self._items)

    async def bring_to_front(self) -> None:
        return None

    async def evaluate(self, script: str) -> None:
        return None

    async def screenshot(self, path: str, **kwargs: object) -> None:
        from pathlib import Path

        Path(path).write_bytes(b"png")


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    directory = tmp_path / "data"
    monkeypatch.setattr(quota_app, "DATA_DIR", directory)
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", directory / "screenshots")
    monkeypatch.setattr(quota_app, "DB_PATH", directory / "quota.sqlite3")
    return directory


@pytest.fixture()
def sent(monkeypatch):
    calls: list[dict[str, object]] = []

    async def fake_notify(item, screenshot_path):
        calls.append(item)

    monkeypatch.setattr(quota_app, "_notify_post", fake_notify)
    return calls


def _fresh(text: str, pid: str) -> dict[str, str]:
    return _post(pid, text, 0.5) | {
        "posted_at": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        "url": f"/thsottiaux/status/{pid}",
    }


def test_schema_changed_capture_serves_viewport_screenshot(data_dir):
    page = FakeXPage([])

    result = asyncio.run(quota_app._capture(page, quota_app.X_PROVIDER))

    assert result["status"] == "schema_changed"
    assert result["screenshot_path"].read_bytes() == b"png"
    record = quota_app.latest(include_disabled=True)["providers"][quota_app.X_PROVIDER]
    assert record["status"] == "schema_changed"
    assert record["screenshot_url"].endswith(f"/captures/{record['id']}/screenshot")
    assert quota_app.screenshot(record["id"]).path == str(result["screenshot_path"])


def test_partial_capture_keeps_screenshot_and_notifies_verified_text(data_dir, sent, monkeypatch):
    async def translate(text):
        return None

    monkeypatch.setattr(quota_app, "translate_text", translate)
    page = FakeXPage([
        _fresh("", "111"),
        _fresh("Limits reset", "222"),
        _fresh("", "333") | {"has_media": True},
    ])

    result = asyncio.run(quota_app._capture(page, quota_app.X_PROVIDER))

    assert result["status"] == "partial"
    assert [p["content_status"] for p in result["fields"]["posts"]] == ["unreadable", "text", "media_only"]
    assert [p["id"] for p in sent] == ["222"]
    assert result["screenshot_path"].is_file()
    card = quota_app.latest(include_disabled=True)["providers"][quota_app.X_PROVIDER]["card"]
    assert card["status_label"] == "部分帖子正文未提取"
    assert card["screenshot_url"]


@pytest.mark.skipif(not which("google-chrome"), reason="需要本机 Chromium 浏览器验证 X DOM")
def test_read_posts_supports_semantic_articles_without_test_ids_or_time():
    from patchright.async_api import async_playwright

    async def read_posts():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=which("google-chrome"))
            try:
                page = await browser.new_page()
                await page.set_content("""
                    <main>
                      <div role="article">
                        <a href="/author/status/2130209164953841732">Dec 8</a>
                        <article role="none">
                          <div role="link">
                            <div dir="auto" class="whitespace-pre-wrap"><span hidden>Limits reset today</span></div>
                          </div>
                          <div role="link">
                            <a href="/quoted/status/2130209164953841733"></a>
                            <article>
                              <a href="/quoted/status/2130209164953841733">Dec 8</a>
                              <div dir="auto" lang="en">Quoted text</div>
                            </article>
                          </div>
                          <a href="/author/status/2130209164953841732/analytics">views</a>
                        </article>
                      </div>
                      <article data-testid="tweet">
                        <a href="/legacy/status/123"><time datetime="2026-12-07T08:00:00Z">Dec 7</time></a>
                        <div data-testid="tweetText">Legacy text</div>
                      </article>
                      <div role="article">
                        <a href="/media/status/2130209164953841734">Dec 8</a>
                        <a href="/media/status/2130209164953841734/photo/1"><img alt="Photo"></a>
                      </div>
                      <article>
                        <a href="https://example.org/other/status/2130209164953841735">External link</a>
                      </article>
                    </main>
                    """)
                return await quota_app._read_posts(page)
            finally:
                await browser.close()

    posts = asyncio.run(read_posts())
    assert [(post["id"], post["author"], post["text"]) for post in posts] == [
        ("2130209164953841732", "@author", "Limits reset today"),
        ("123", "@legacy", "Legacy text"),
        ("2130209164953841734", "@media", ""),
    ]
    assert posts[0]["posted_at"] == "2026-12-08T07:53:36.954000+00:00"
    assert posts[1]["posted_at"] == "2026-12-07T08:00:00Z"
    assert posts[0]["quoted_post"] == {
        "author": "@quoted",
        "text": "Quoted text",
        "url": "https://x.com/quoted/status/2130209164953841733",
    }
    assert posts[2]["content_status"] == "media_only"


def test_capture_stores_posts_and_notifies_reset_hits_once(data_dir, sent):
    page = FakeXPage([_fresh("All reset for everyone. Enjoy the week.", "111"),
                      _fresh("I think I can officially say: we are so back", "222")])

    first = asyncio.run(quota_app._capture(page, quota_app.X_PROVIDER))
    assert first["status"] == "healthy"
    assert [item["id"] for item in first["new_posts"]] == ["111"]  # 玩梗那条不推送
    assert len(sent) == 1

    second = asyncio.run(quota_app._capture(page, quota_app.X_PROVIDER))
    assert second["new_posts"] == []  # 同一条帖子只推一次
    assert len(sent) == 1

    conn = quota_app._db()
    row = conn.execute(
        "SELECT fields_json FROM captures WHERE provider=? ORDER BY id DESC LIMIT 1",
        (quota_app.X_PROVIDER,),
    ).fetchone()
    conn.close()
    posts = json.loads(row["fields_json"])["posts"]
    assert [item["is_reset"] for item in posts] == [True, False]  # 两条都入库，只是标记不同


def test_capture_marks_schema_change_when_no_posts_found(data_dir, sent):
    result = asyncio.run(quota_app._capture(FakeXPage([]), quota_app.X_PROVIDER))

    assert result["status"] == "schema_changed"
    assert result["new_posts"] == []
    assert sent == []


def _captured(posts: list[dict[str, str]]) -> dict[str, object]:
    return {"provider": quota_app.X_PROVIDER, "status": "healthy", "fields": {"posts": posts}}


def test_daily_report_line_shows_the_latest_hit():
    segments = quota_app._watch_segments(_captured([
        _fresh("All reset for everyone", "111"),
        _fresh("we are so back", "222"),
    ]))

    assert len(segments) == 1
    assert "All reset for everyone" in segments[0]["text"]


def test_daily_report_line_survives_empty_and_missing_fields():
    """⚠️ 这一行抛异常会让整档日报丢失：_maybe_daily_report 已经把 meta 落库，
    异常被 _run 的 except 吞掉，那一档不会补发。"""
    for item in ({"provider": quota_app.X_PROVIDER, "status": "healthy", "fields": {}},
                 {"provider": quota_app.X_PROVIDER, "status": "schema_changed", "fields": None},
                 _captured([_fresh("we are so back", "333")])):
        segments = quota_app._watch_segments(item)
        assert len(segments) == 1
        assert "24h 内无重置相关动态" in segments[0]["text"]


def test_daily_report_line_with_translation():
    post = _fresh("All reset for everyone", "111")
    post["text_zh"] = "所有人全部重置"
    segments = quota_app._watch_segments(_captured([post]))
    assert len(segments) == 2
    assert "All reset for everyone" in segments[0]["text"]
    assert "翻译：所有人全部重置" in segments[1]["text"]
    assert "<font color='grey'>" in segments[1]["text"]


def test_notify_x_post_includes_grey_chinese_translation(monkeypatch):
    sent = []

    async def fake_notify(*args, **kwargs):
        sent.append((args, kwargs))

    monkeypatch.setattr(quota_app, "_notify", fake_notify)

    item = {
        "id": "12345",
        "url": "https://x.com/thsottiaux/status/12345",
        "posted_at": "2026-10-06T07:13:54.000Z",
        "author": "@thsottiaux",
        "text": "Auto-review is now free",
        "text_zh": "自动审核现已免费",
    }
    asyncio.run(quota_app._notify_post(item, None))
    assert len(sent) == 1
    args, kwargs = sent[0]
    segments = kwargs["segments"]
    assert any("Auto-review is now free" in s["text"] for s in segments)
    assert any("翻译：自动审核现已免费" in s["text"] and "<font color='grey'>" in s["text"] for s in segments)


def test_notify_post_custom_x_account_bilingual_and_screenshot_caption(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_ENDPOINT", "http://127.0.0.1:18020/send")
    monkeypatch.setenv("NOTIFY_SOURCE_TOKEN", "test-token")
    monkeypatch.setattr(quota_app, "DATA_DIR", tmp_path)

    quota_app.add_x_watch_target(
        quota_app.AddXTargetRequest(handle="_mohansolo", name="Varun Mohan (AGY)", cdp_port=9224)
    )

    shot = tmp_path / "x-_mohansolo-1796197355.png"
    shot.write_bytes(b"pngdata")

    payloads: list[dict] = []

    class _FakeResp:
        def read(self) -> bytes:
            return b"ok"

    def fake_urlopen(req, timeout=20):
        payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr(quota_app.urllib.request, "urlopen", fake_urlopen)

    item = {
        "id": "2127648858826223888",
        "url": "https://x.com/_mohansolo/status/2127648858826223888",
        "posted_at": "2026-12-02T07:00:00Z",
        "author": "@_mohansolo",
        "watch_account": "_mohansolo",
        "text": "Resetting Gemini quota on AGY for all users",
        "text_zh": "为所有用户重置 AGY 上的 Gemini 配额",
    }
    asyncio.run(quota_app._notify_post(item, shot))

    assert len(payloads) == 1
    p = payloads[0]
    assert p["event"] == "quota.x_post"
    assert p["title"] == "@_mohansolo 发布重置相关动态"
    assert p["dedup_key"] == "quota:x_post:_mohansolo:2127648858826223888"
    assert p["images"][0]["caption"] == "Varun Mohan (AGY) 截图"
    seg_texts = [s.get("text", "") for s in p["segments"] if s.get("kind") == "text"]
    assert any("Resetting Gemini quota on AGY for all users" in t for t in seg_texts)
    assert any("翻译：为所有用户重置 AGY 上的 Gemini 配额" in t and "<font color='grey'>" in t for t in seg_texts)
