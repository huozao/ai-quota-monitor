"""Gemini / Antigravity 额度采集、解析、归一化、拓扑与卡片回归测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from quota_monitor import app as quota_app
from quota_monitor.browser import resolve_runtime_topology, url_matches_target
from quota_monitor.chart import generate_weekly_trend_chart
from quota_monitor.core import (
    gemini_reset_sections,
    get_chrome_instances,
    normalize_reset,
    provider_kind,
    resolve_accounts,
    weekly_reset_candidate,
)


# 逐字取自 2027-01-02 WebDock2 Chrome 9225 (www.nada.cn) 实测页面渲染文本
GEMINI_ZH_SAMPLE = """用量限额
PRO

方案的用量限额决定你在一段时间内可享受的 Gemini 用量。高级模型和功能可能会消耗更多额度。了解详情

刚刚更新

当前用量
info
已使用 0%
重置时间：5:17
每周限额
重置时间：1月7日15:17
已使用 0%
使用 AI Ultra，用量限额是原来的 5 倍
US$99.99/月
升级
"""

GEMINI_ZH_USED_SAMPLE = """用量限额
PRO

当前用量
info
已使用 35%
重置时间：14:30
每周限额
重置时间：1月7日15:17
已使用 20%
使用 AI Ultra，用量限额是原来的 5 倍
升级
"""

GEMINI_EN_SAMPLE = """Gemini
Usage limits
PRO

Your plan's limits determine how much you can use Gemini over time. Advanced models and features can take up more usage. Learn more

Updated just now

Current usage
info
0% used
Resets at 5:17 AM
Weekly limit
Resets Jan 7 at 3:17 PM
0% used
Get 5x more usage with AI Ultra
$99.99/month
Upgrade
"""


def test_gemini_provider_kind_and_account_resolution():
    assert provider_kind("gemini") == "gemini"
    assert provider_kind("gemini_nada") == "gemini"
    assert provider_kind("gemini-2") == "gemini"

    # 通过 QUOTA_GEMINI_ACCOUNTS 绑定到已有 9225 浏览器实例
    accounts = resolve_accounts(
        raw_codex_accounts="codex:9224:ishell168,codex_2:9225:www.nada.cn",
        raw_gemini_accounts="gemini:9225:www.nada.cn@gmail.com",
        x_account="thsottiaux",
    )
    ids = [a["id"] for a in accounts]
    assert ids == ["codex", "codex_2", "gemini", "claude", "x-thsottiaux"]
    gemini = next(a for a in accounts if a["id"] == "gemini")
    assert gemini["kind"] == "gemini"
    assert gemini["name"] == "Gemini (www.nada.cn)"
    assert gemini["cdp_port"] == 9225
    assert gemini["url"] == "https://gemini.google.com/usage"
    assert gemini["icon"] == "✦"

    instances = get_chrome_instances(accounts)
    assert [i["port"] for i in instances] == [9224, 9225]
    inst_9225 = next(i for i in instances if i["port"] == 9225)
    assert inst_9225["target_ids"] == ["codex_2", "gemini"]
    assert "https://chatgpt.com/codex" in inst_9225["urls"]
    assert "https://gemini.google.com/usage" in inst_9225["urls"]


def test_gemini_in_raw_json_accounts():
    raw = json.dumps([
        {"id": "codex", "kind": "codex", "port": 9224, "name": "Codex (ishell168)"},
        {"id": "codex_2", "kind": "codex", "port": 9225, "name": "Codex (www.nada.cn)"},
        {"id": "gemini", "kind": "gemini", "port": 9225, "name": "Gemini (www.nada.cn)"},
    ])
    accounts = resolve_accounts(raw_accounts=raw)
    gemini = next(a for a in accounts if a["id"] == "gemini")
    assert gemini["url"] == "https://gemini.google.com/usage"
    assert gemini["icon"] == "✦"
    assert gemini["color"] == "purple"
    assert gemini["cdp_port"] == 9225


def test_gemini_runtime_topology_env_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTA_CODEX_ACCOUNTS", "codex:9224:ishell168,codex_2:9225:www.nada.cn")
    monkeypatch.setenv("QUOTA_GEMINI_ACCOUNTS", "gemini:9225:www.nada.cn")
    monkeypatch.setenv("QUOTA_GEMINI_ENABLED", "false")
    all_targets, active_targets, _, _ = resolve_runtime_topology(data_dir=tmp_path)
    assert any(t["id"] == "gemini" and not t["enabled"] for t in all_targets)
    assert all(t["id"] != "gemini" for t in active_targets)


def test_gemini_reset_sections_and_normalization():
    zh_sec = gemini_reset_sections(GEMINI_ZH_SAMPLE)
    assert zh_sec["anchored"] is True
    assert zh_sec["session_reset"] == "5:17"
    assert zh_sec["weekly_reset"] == "1月7日15:17"

    en_sec = gemini_reset_sections(GEMINI_EN_SAMPLE)
    assert en_sec["anchored"] is True
    assert en_sec["session_reset"] == "5:17 AM"
    assert en_sec["weekly_reset"] == "Jan 7 at 3:17 PM"

    now = datetime(2027, 1, 2, 1, 51, 59, tzinfo=timezone.utc)
    assert normalize_reset("5:17", now) == datetime(2027, 1, 2, 5, 17, tzinfo=timezone.utc)
    assert normalize_reset("1月7日15:17", now) == datetime(2027, 1, 7, 15, 17, tzinfo=timezone.utc)
    assert normalize_reset("5:17 AM", now) == datetime(2027, 1, 2, 5, 17, tzinfo=timezone.utc)
    assert normalize_reset("Jan 7 at 3:17 PM", now) == datetime(2027, 1, 7, 15, 17, tzinfo=timezone.utc)
    assert normalize_reset("Wed at 3:17 PM", now) == datetime(2027, 1, 6, 15, 17, tzinfo=timezone.utc)
    assert normalize_reset("1月7日 下午3:17", now) == datetime(2027, 1, 7, 15, 17, tzinfo=timezone.utc)
    assert normalize_reset("明天 5:17", now) == datetime(2027, 1, 3, 5, 17, tzinfo=timezone.utc)
    assert normalize_reset("3小时25分钟", now) == datetime(2027, 1, 2, 5, 16, 59, tzinfo=timezone.utc)
    # 跨年场景（12月30日看1月7日）
    year_end = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    assert normalize_reset("1月7日15:17", year_end) == datetime(2027, 1, 7, 15, 17, tzinfo=timezone.utc)
    # 回归防误匹配：5 May 不得被当成 5 分钟
    assert normalize_reset("5 May", now) is None


def test_parse_gemini_zh_and_en():
    fields_zh, conf_zh, status_zh = quota_app._parse("gemini", GEMINI_ZH_USED_SAMPLE)
    assert status_zh == "healthy"
    assert conf_zh >= 0.9
    assert fields_zh["used"] == "35%"
    assert fields_zh["remaining"] == "65%"
    assert fields_zh["weekly_used_percent"] == "20%"
    assert fields_zh["weekly_remaining"] == "80%"
    assert fields_zh["reset_at"] == "14:30"
    assert fields_zh["weekly_reset_at"] == "1月7日15:17"
    assert fields_zh["plan"] == "PRO"

    fields_en, conf_en, status_en = quota_app._parse("gemini", GEMINI_EN_SAMPLE)
    assert status_en == "healthy"
    assert conf_en >= 0.9
    assert fields_en["used"] == "0%"
    assert fields_en["remaining"] == "100%"
    assert fields_en["weekly_used_percent"] == "0%"
    assert fields_en["weekly_remaining"] == "100%"
    assert fields_en["reset_at"] == "5:17 AM"
    assert fields_en["weekly_reset_at"] == "Jan 7 at 3:17 PM"
    assert fields_en["plan"] == "PRO"

    # 加载骨架屏状态 -> loading，触发重试
    _, _, status_loading = quota_app._parse("gemini", "用量限额\nPRO\n")
    assert status_loading == "loading"

    # 登录墙状态 -> auth_required
    _, _, status_auth = quota_app._parse("gemini", "Sign in to Gemini\nChoose an account\n")
    assert status_auth == "auth_required"


def test_gemini_url_matching_and_wake_navigation():
    target = {"id": "gemini", "kind": "gemini", "url": "https://gemini.google.com/usage"}
    assert url_matches_target("https://gemini.google.com/usage?pli=1", target)
    assert url_matches_target("about:blank#quota-target=gemini", target)
    assert not url_matches_target("about:blank#quota-target=codex_2", target)
    assert not url_matches_target("https://chatgpt.com/codex/cloud/settings/usage", target)

    assert quota_app._needs_wake_navigation("about:blank#quota-target=gemini", target) is True
    assert quota_app._needs_wake_navigation("https://gemini.google.com/app", target) is True
    assert quota_app._needs_wake_navigation("https://gemini.google.com/usage?pli=1", target) is False


def test_gemini_card_model_and_trend_chart(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", tmp_path / "screenshots")
    monkeypatch.setattr(quota_app, "DB_PATH", tmp_path / "quota.sqlite3")
    monkeypatch.setenv("QUOTA_GEMINI_ACCOUNTS", "gemini:9225:www.nada.cn")

    class _Locator:
        def __init__(self, text: str) -> None:
            self._text = text

        async def inner_text(self, timeout: int = 0) -> str:
            return self._text

    class _Mouse:
        async def move(self, x: int, y: int) -> None:
            return None

    class _FakeGeminiPage:
        url = "https://gemini.google.com/usage?pli=1"
        mouse = _Mouse()

        def __init__(self, text: str) -> None:
            self._text = text

        async def reload(self, **kwargs: object) -> None:
            return None

        async def wait_for_timeout(self, ms: int) -> None:
            return None

        def locator(self, selector: str) -> _Locator:
            return _Locator(self._text)

        async def bring_to_front(self) -> None:
            return None

        async def evaluate(self, script: str, arg: object = None) -> None:
            return None

        async def goto(self, url: str, **kwargs: object) -> None:
            self.url = url

        async def screenshot(self, path: str, **kwargs: object) -> None:
            Path(path).write_bytes(b"png")

    result = asyncio.run(quota_app._capture(_FakeGeminiPage(GEMINI_ZH_USED_SAMPLE), "gemini"))
    assert result["status"] == "healthy"
    assert result["fields"]["remaining"] == "65%"
    assert result["fields"]["weekly_remaining"] == "80%"
    assert result["fields"].get("reset_at_iso")
    assert result["fields"].get("weekly_reset_at_iso")

    latest = quota_app.latest()
    assert "gemini" in latest["providers"]
    item = latest["providers"]["gemini"]
    card = item["card"]
    assert card["kind"] == "quota"
    assert card["title"] == "Gemini (www.nada.cn)"
    assert card["icon"] == "✦"
    assert [m["label"] for m in card["metrics"]] == ["当前用量", "周额度"]
    assert [m["value"] for m in card["metrics"]] == ["65%", "80%"]
    assert any(n["key"] == "plan" and "PRO" in n["text"] for n in card["extra_notes"])

    # 周额度重置检测兼容
    old = {"status": "healthy", "fields": {"weekly_remaining": "20%", "weekly_reset_at": "1月7日15:17"}}
    new = {"status": "healthy", "fields": {"weekly_remaining": "100%", "weekly_reset_at": "1月14日15:17"}}
    assert weekly_reset_candidate(new, old) is True

    # 趋势图生成兼容
    conn = quota_app._db()
    png = generate_weekly_trend_chart(provider="gemini", conn=conn, title_label="Gemini (www.nada.cn)")
    conn.close()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
