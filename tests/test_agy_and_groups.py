"""Antigravity Web 额度解析、第三方模型周重置、账号归组与多色综合趋势图测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from quota_monitor import app as quota_app
from quota_monitor.browser import url_matches_target
from quota_monitor.chart import generate_multi_series_trend_chart
from quota_monitor.core import (
    AGY_USAGE_URL,
    agy_quota_sections,
    normalize_reset,
    resolve_accounts,
    third_party_weekly_reset_candidate,
)


# 逐字取自 2027-01-02 WebDock2 Chrome 9225 (www.nada.cn) 实测 Antigravity Web Settings > Usage
AGY_USAGE_SAMPLE = """PREFERENCES
General
AGENT
Models
Usage
Permissions
www.nada.cn@gmail.com
Usage
Manage your plan, model quota, and credits.
Plan
Your plan: Google AI Pro
You can upgrade to a Google AI Ultra plan to receive higher rate limits.
Upgrade to AI Ultra
Gemini Models
Weekly Limit Remaining
You have used some of your weekly limit, it will fully refresh in 4 days, 23 hours.
92%
Five Hour Limit Remaining
You have used some of your 5-hour limit, it will fully refresh in 9 minutes.
66%
Claude and GPT models
Weekly Limit Remaining
You have used some of your weekly limit, it will fully refresh in 4 days, 8 hours.
50%
Five Hour Limit Remaining
100%
Usage settings loaded
"""


def test_agy_quota_sections_and_parse():
    sec = agy_quota_sections(AGY_USAGE_SAMPLE)
    assert sec["anchored"] is True
    assert sec["plan"] == "Google AI Pro"
    assert sec["gemini"]["weekly"] == {"remaining": "92%", "reset_at": "4 days, 23 hours"}
    assert sec["gemini"]["five_hour"] == {"remaining": "66%", "reset_at": "9 minutes"}
    assert sec["third_party"]["weekly"] == {"remaining": "50%", "reset_at": "4 days, 8 hours"}
    assert sec["third_party"]["five_hour"] == {"remaining": "100%", "reset_at": None}

    fields, conf, status = quota_app._parse("agy", AGY_USAGE_SAMPLE)
    assert status == "healthy"
    assert conf >= 0.9
    assert fields["remaining"] == "66%"
    assert fields["used"] == "34%"
    assert fields["weekly_remaining"] == "92%"
    assert fields["weekly_used_percent"] == "8%"
    assert fields["reset_at"] == "9 minutes"
    assert fields["weekly_reset_at"] == "4 days, 23 hours"
    assert fields["third_party_remaining"] == "100%"
    assert fields["third_party_weekly_remaining"] == "50%"
    assert fields["third_party_weekly_reset_at"] == "4 days, 8 hours"
    assert fields["plan"] == "Google AI Pro"

    now = datetime(2027, 1, 2, 4, 21, 0, tzinfo=timezone.utc)
    assert normalize_reset("4 days, 23 hours", now) == now + timedelta(days=4, hours=23)
    assert normalize_reset("9 minutes", now) == now + timedelta(minutes=9)
    assert normalize_reset("4 days, 8 hours", now) == now + timedelta(days=4, hours=8)

    # 骨架屏 / 未切到 Usage 页 -> loading
    _, _, status_loading = quota_app._parse("agy", "General\nGeneral settings loaded\n")
    assert status_loading == "loading"

    # 未登录页 -> auth_required
    _, _, status_auth = quota_app._parse("agy", "Sign in to continue\nChoose an account\n")
    assert status_auth == "auth_required"


def test_third_party_weekly_reset_candidate():
    old = {"status": "healthy", "fields": {"third_party_weekly_remaining": "50%", "third_party_weekly_reset_at": "4 days, 8 hours"}}
    new = {"status": "healthy", "fields": {"third_party_weekly_remaining": "100%", "third_party_weekly_reset_at": "6 days, 23 hours"}}
    assert third_party_weekly_reset_candidate(new, old) is True
    assert third_party_weekly_reset_candidate(old, old) is False


def test_agy_url_matching_and_wake_navigation():
    target = {"id": "agy", "kind": "agy", "url": AGY_USAGE_URL}
    assert url_matches_target(AGY_USAGE_URL, target)
    assert url_matches_target("about:blank#quota-target=agy", target)
    assert not url_matches_target("about:blank#quota-target=gemini", target)
    assert not url_matches_target("https://gemini.google.com/usage", target)

    assert quota_app._needs_wake_navigation("about:blank#quota-target=agy", target) is True
    assert quota_app._needs_wake_navigation("https://antigravity.google.com/remote", target) is True
    assert quota_app._needs_wake_navigation(AGY_USAGE_URL, target) is False


def test_account_groups_and_multi_series_trend_chart(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quota_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", tmp_path / "screenshots")
    monkeypatch.setattr(quota_app, "DB_PATH", tmp_path / "quota.sqlite3")

    raw_accounts = json.dumps([
        {"id": "codex", "kind": "codex", "port": 9224, "name": "Codex (ishell168)", "group": "ishell168"},
        {"id": "codex_2", "kind": "codex", "port": 9225, "name": "Codex (www.nada.cn)", "group": "www.nada.cn"},
        {"id": "agy", "kind": "agy", "port": 9225, "name": "Antigravity (www.nada.cn)", "group": "www.nada.cn"},
        {"id": "gemini", "kind": "gemini", "port": 9225, "name": "Gemini (www.nada.cn)", "group": "www.nada.cn"},
        {"id": "x-thsottiaux", "kind": "x", "port": 9224, "account": "thsottiaux", "name": "@thsottiaux"},
    ])
    monkeypatch.setenv("QUOTA_ACCOUNTS", raw_accounts)

    targets = resolve_accounts(raw_accounts=raw_accounts)
    agy_t = next(t for t in targets if t["id"] == "agy")
    assert agy_t["url"] == AGY_USAGE_URL
    assert agy_t["group"] == "www.nada.cn"

    groups = quota_app.build_account_groups(targets)
    assert [g["id"] for g in groups] == ["ishell168", "www.nada.cn"]
    nada = groups[1]
    assert nada["providers"] == ["codex_2", "agy", "gemini"]
    assert [s["label"] for s in nada["series"]] == [
        "Codex",
        "AGY · Gemini",
        "AGY · Claude/GPT",
        "Gemini 网页",
    ]
    assert len({s["color"] for s in nada["series"]}) == 4

    # 写入三条模拟健康采集并验证 API 与多曲线趋势图 PNG
    conn = quota_app._db()
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO captures(provider,captured_at,url,text,fields_json,status,confidence) VALUES(?,?,?,?,?,?,?)",
        ("codex_2", now_iso, "https://chatgpt.com/codex/cloud/settings/usage", "ok",
         json.dumps({"monthly_remaining": "81%", "monthly_used_percent": "19%", "window": "monthly"}), "healthy", 1.0),
    )
    conn.execute(
        "INSERT INTO captures(provider,captured_at,url,text,fields_json,status,confidence) VALUES(?,?,?,?,?,?,?)",
        ("agy", now_iso, AGY_USAGE_URL, AGY_USAGE_SAMPLE,
         json.dumps({
             "remaining": "66%", "used": "34%", "weekly_remaining": "92%", "weekly_used_percent": "8%",
             "third_party_remaining": "100%", "third_party_weekly_remaining": "50%",
             "third_party_weekly_used_percent": "50%", "plan": "Google AI Pro",
         }), "healthy", 1.0),
    )
    conn.execute(
        "INSERT INTO captures(provider,captured_at,url,text,fields_json,status,confidence) VALUES(?,?,?,?,?,?,?)",
        ("gemini", now_iso, "https://gemini.google.com/usage", "ok",
         json.dumps({"remaining": "100%", "weekly_remaining": "100%", "plan": "PRO"}), "healthy", 1.0),
    )
    conn.commit()

    png_bytes = generate_multi_series_trend_chart(
        conn=conn,
        series_specs=quota_app._group_series_specs(nada),
        title="www.nada.cn · 额度综合趋势",
    )
    conn.close()
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    latest = quota_app.latest()
    assert [g["id"] for g in latest["account_groups"]] == ["ishell168", "www.nada.cn"]
    agy_card = latest["providers"]["agy"]["card"]
    assert len(agy_card["sub_sections"]) == 2
    assert [s["label"] for s in agy_card["sub_sections"]] == ["AGY · Gemini", "AGY · Claude/GPT"]

    hist = quota_app.history(limit=20)
    assert [g["id"] for g in hist["account_groups"]] == ["ishell168", "www.nada.cn"]

    resp = quota_app.group_trend("www.nada.cn")
    assert resp.media_type == "image/png"
    assert resp.body[:8] == b"\x89PNG\r\n\x1a\n"

    agy_resp = quota_app.provider_trend("agy")
    assert agy_resp.media_type == "image/png"
    assert agy_resp.body[:8] == b"\x89PNG\r\n\x1a\n"
