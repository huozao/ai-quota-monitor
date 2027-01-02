"""Tests for per-account/feature and per-browser enable/disable controls."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from quota_monitor import app as quota_app
from quota_monitor import browser as quota_browser
from quota_monitor.core import (
    get_chrome_instances,
    load_control_state,
    resolve_accounts,
    save_control_state,
)


def test_resolve_accounts_supports_disable_flags_and_overrides():
    accounts = resolve_accounts(
        raw_codex_accounts="codex:9224:alice,codex_2:9225:bob",
        x_account="thsottiaux",
        include_claude=False,
        disabled_targets={"x-thsottiaux"},
        include_disabled=True,
    )
    by_id = {a["id"]: a for a in accounts}
    assert by_id["codex"]["enabled"] is True
    assert by_id["codex_2"]["enabled"] is True
    assert by_id["claude"]["enabled"] is False
    assert by_id["claude"]["config_enabled"] is False
    assert by_id["x-thsottiaux"]["enabled"] is False

    # Runtime override re-enables claude even when env default is disabled
    overridden = resolve_accounts(
        raw_codex_accounts="codex:9224:alice,codex_2:9225:bob",
        x_account="thsottiaux",
        include_claude=False,
        target_overrides={"claude": True, "codex_2": False},
        include_disabled=False,
    )
    assert [a["id"] for a in overridden] == ["codex", "claude", "x-thsottiaux"]


def test_resolve_accounts_json_enabled_flag():
    raw = json.dumps([
        {"id": "codex", "port": 9224, "name": "Codex", "enabled": True},
        {"id": "claude", "port": 9224, "name": "Claude", "enabled": False},
    ])
    active = resolve_accounts(raw_accounts=raw, include_disabled=False)
    assert [a["id"] for a in active] == ["codex"]

    all_items = resolve_accounts(raw_accounts=raw, include_disabled=True)
    assert [a["enabled"] for a in all_items] == [True, False]


def test_get_chrome_instances_filters_disabled_target_urls_and_ports():
    all_accounts = resolve_accounts(
        raw_codex_accounts="codex:9224:alice,codex_2:9225:bob",
        x_account="thsottiaux",
        include_claude=False,
        include_disabled=True,
    )
    instances = get_chrome_instances(
        all_accounts,
        "/data/profiles",
        disabled_ports={"9225"},
    )
    by_port = {inst["port"]: inst for inst in instances}
    assert by_port[9224]["enabled"] is True
    assert "https://chatgpt.com/codex" in by_port[9224]["urls"]
    assert "https://claude.ai/" not in by_port[9224]["urls"]
    assert by_port[9224]["active_target_ids"] == ["codex", "x-thsottiaux"]
    assert by_port[9225]["enabled"] is False


def test_control_state_roundtrip_and_resilience(tmp_path: Path):
    state_file = tmp_path / "control_state.json"
    assert load_control_state(state_file) == {"targets": {}, "browsers": {}, "extra_targets": []}

    state_file.write_text("{corrupt", encoding="utf-8")
    assert load_control_state(state_file) == {"targets": {}, "browsers": {}, "extra_targets": []}

    save_control_state(state_file, {"targets": {"claude": False}, "browsers": {"9225": False}})
    assert load_control_state(state_file) == {
        "targets": {"claude": False},
        "browsers": {"9225": False},
        "extra_targets": [],
    }


def test_prepare_profile_dir_and_build_chrome_command(tmp_path: Path):
    profile = tmp_path / "profile"
    (profile / "Default").mkdir(parents=True)
    (profile / "SingletonLock").write_text("lock", encoding="utf-8")
    prefs = profile / "Default" / "Preferences"
    prefs.write_text(json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}), encoding="utf-8")

    quota_browser.prepare_profile_dir(profile)
    assert not (profile / "SingletonLock").exists()
    sanitized = json.loads(prefs.read_text(encoding="utf-8"))
    assert sanitized["profile"]["exit_type"] == "Normal"
    assert sanitized["profile"]["exited_cleanly"] is True

    cmd = quota_browser.build_chrome_command(
        {
            "port": 9225,
            "profile_dir": str(profile),
            "pos": "680,0",
            "size": "680,768",
            "urls": ["https://chatgpt.com/codex"],
        },
        chrome_bin="/usr/bin/webdock-chrome",
        proxy_server="http://127.0.0.1:7897",
    )
    assert "--remote-debugging-port=9225" in cmd
    assert "--proxy-server=http://127.0.0.1:7897" in cmd
    assert cmd[-1] == "https://chatgpt.com/codex"

    lazy_cmd = quota_browser.build_chrome_command(
        {
            "port": 9225,
            "profile_dir": str(profile),
            "pos": "680,0",
            "size": "680,768",
            "urls": ["https://chatgpt.com/codex", "https://gemini.google.com/usage"],
        },
        chrome_bin="/usr/bin/webdock-chrome",
        lazy_startup=True,
    )
    assert lazy_cmd[-1] == "about:blank"
    assert "https://chatgpt.com/codex" not in lazy_cmd
    assert "https://gemini.google.com/usage" not in lazy_cmd


def test_should_lazy_start_pages_respects_attach_and_hibernate(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QUOTA_PAGE_HIBERNATE", "true")
    monkeypatch.setenv("QUOTA_LAZY_STARTUP", "true")
    assert quota_browser._should_lazy_start_pages(tmp_path) is False
    (tmp_path / "ATTACH_ENABLED").touch()
    assert quota_browser._should_lazy_start_pages(tmp_path) is True
    monkeypatch.setenv("QUOTA_PAGE_HIBERNATE", "false")
    assert quota_browser._should_lazy_start_pages(tmp_path) is False


def test_find_browser_pids_ignores_child_subprocesses(tmp_path: Path):
    proc_root = tmp_path / "proc"
    main_dir = proc_root / "101"
    renderer_dir = proc_root / "102"
    other_dir = proc_root / "103"
    for d in (main_dir, renderer_dir, other_dir):
        d.mkdir(parents=True)

    (main_dir / "cmdline").write_bytes(
        b"/opt/google/chrome/chrome\x00--remote-debugging-port=9225\x00--user-data-dir=/tmp/p\x00"
    )
    (renderer_dir / "cmdline").write_bytes(
        b"/opt/google/chrome/chrome\x00--type=renderer\x00--remote-debugging-port=9225\x00"
    )
    (other_dir / "cmdline").write_bytes(
        b"/opt/google/chrome/chrome\x00--remote-debugging-port=9224\x00"
    )

    assert quota_browser.find_browser_pids(9225, proc_root=proc_root) == [101]
    assert quota_browser.find_browser_pids(9224, proc_root=proc_root) == [103]


def test_close_target_tabs_via_cdp(monkeypatch):
    tabs = [
        {"id": "tab-codex", "type": "page", "url": "https://chatgpt.com/codex/cloud/settings/usage"},
        {"id": "tab-claude", "type": "page", "url": "https://claude.ai/settings/usage"},
        {"id": "tab-claude-hib", "type": "page", "url": "about:blank#quota-target=claude"},
    ]
    closed_urls: list[str] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def fake_urlopen(url: str, timeout: float = 1.5):
        if url.endswith("/json/list"):
            return _FakeResp(json.dumps(tabs).encode("utf-8"))
        closed_urls.append(url)
        return _FakeResp(b"Target is closing")

    monkeypatch.setattr(quota_browser.urllib.request, "urlopen", fake_urlopen)
    closed = quota_browser.close_target_tabs_via_cdp(
        9224,
        {"id": "claude", "kind": "claude"},
        active_kinds_on_port={"codex"},
    )
    assert closed == 2
    assert closed_urls == [
        "http://127.0.0.1:9224/json/close/tab-claude",
        "http://127.0.0.1:9224/json/close/tab-claude-hib",
    ]


def test_claude_disabled_hides_from_active_targets_latest_and_history(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(quota_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(quota_app, "DB_PATH", data_dir / "quota.sqlite3")
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", data_dir / "screenshots")
    monkeypatch.setattr(quota_app, "ENABLE_FILE", data_dir / "ATTACH_ENABLED")

    conn = quota_app._db()
    conn.execute(
        "INSERT INTO captures (provider, captured_at, url, text, fields_json, status, confidence) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("codex", "2026-10-30T10:00:00+00:00", "https://chatgpt.com/codex", "ok", '{"remaining": "90%"}', "healthy", 0.9),
    )
    conn.execute(
        "INSERT INTO captures (provider, captured_at, url, text, fields_json, status, confidence) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("claude", "2026-10-30T10:00:00+00:00", "https://claude.ai/settings/usage", "ok", '{"remaining": "80%"}', "healthy", 0.9),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("QUOTA_CLAUDE_ENABLED", "false")

    active_ids = [t["id"] for t in quota_app.get_active_targets()]
    assert "claude" not in active_ids
    assert "codex" in active_ids

    latest_data = quota_app.latest()
    assert "claude" not in latest_data["providers"]
    assert "codex" in latest_data["providers"]

    history_data = quota_app.history(limit=20)
    assert "claude" not in history_data["providers"]
    assert "claude" not in history_data["provider_order"]

    # include_disabled=True still allows inspecting historical data
    history_all = quota_app.history(limit=20, include_disabled=True)
    assert "claude" in history_all["providers"]
    assert len(history_all["providers"]["claude"]) == 1


def test_unified_control_endpoints_targets_browsers_and_manage_page(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    profile_dir = tmp_path / "profiles"
    data_dir.mkdir()
    profile_dir.mkdir()
    monkeypatch.setattr(quota_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(quota_app, "PROFILE_DIR", profile_dir)
    monkeypatch.setattr(quota_app, "DB_PATH", data_dir / "quota.sqlite3")
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", data_dir / "screenshots")
    monkeypatch.setattr(quota_app, "ENABLE_FILE", data_dir / "ATTACH_ENABLED")
    monkeypatch.setenv("QUOTA_CODEX_ACCOUNTS", "codex:9224:alice,codex_2:9225:bob")

    running_ports = {9224: True, 9225: True}
    monkeypatch.setattr(quota_app, "_cdp_ready", lambda port=9224: running_ports.get(port, False))
    monkeypatch.setattr(quota_app, "is_browser_running", lambda port: running_ports.get(port, False))
    monkeypatch.setattr(quota_app, "close_target_tabs_via_cdp", lambda *args, **kwargs: 1)

    def fake_start(inst: dict[str, Any]) -> dict[str, Any]:
        port = int(inst["port"])
        running_ports[port] = True
        return {"port": port, "running": True, "already_running": False, "pid": 4200 + port}

    def fake_stop(port: int) -> dict[str, Any]:
        running_ports[int(port)] = False
        return {"port": int(port), "running": False, "stopped_pids": [4200 + int(port)]}

    monkeypatch.setattr(quota_app, "start_browser_instance", fake_start)
    monkeypatch.setattr(quota_app, "stop_browser_instance", fake_stop)

    # 1. Disable Claude target
    body = quota_app.disable_target("claude")
    assert body["ok"] is True
    assert body["enabled"] is False
    assert body["closed_tabs"] == 1
    targets = {t["id"]: t for t in body["control"]["targets"]}
    assert targets["claude"]["enabled"] is False
    assert targets["claude"]["effective_enabled"] is False
    assert targets["claude"]["has_override"] is True

    # 2. Offline browser 9225 -> codex_2 pauses and /healthz stays 200 OK
    resp_off = quota_app.disable_browser(9225)
    assert resp_off["ok"] is True
    assert resp_off["enabled"] is False
    browsers = {b["port"]: b for b in resp_off["control"]["browsers"]}
    assert browsers[9225]["enabled"] is False
    assert browsers[9225]["running"] is False
    targets = {t["id"]: t for t in resp_off["control"]["targets"]}
    assert targets["codex_2"]["browser_enabled"] is False
    assert targets["codex_2"]["effective_enabled"] is False

    health = quota_app.healthz()
    assert health["ok"] is True
    assert health["browser_cdp_ports"] == {"9224": True}
    assert health["disabled_browser_ports"] == ["9225"]

    # 3. Online browser 9225 -> restarts and restores codex_2
    resp_on = quota_app.enable_browser(9225)
    assert resp_on["ok"] is True
    assert resp_on["enabled"] is True
    assert running_ports[9225] is True

    # 4. Global attach toggle
    assert quota_app.enable_monitor()["attach_enabled"] is True
    assert (data_dir / "ATTACH_ENABLED").exists()
    assert quota_app.disable_monitor()["attach_enabled"] is False
    assert not (data_dir / "ATTACH_ENABLED").exists()

    # 5. Reset runtime overrides
    reset_resp = quota_app.reset_control_overrides()
    assert reset_resp["ok"] is True
    targets_after = {t["id"]: t for t in reset_resp["control"]["targets"]}
    assert targets_after["claude"]["enabled"] is True
    assert targets_after["claude"]["has_override"] is False

    # 6. Unknown target / port raise HTTP 404
    with pytest.raises(HTTPException) as target_err:
        quota_app.disable_target("nonexistent")
    assert target_err.value.status_code == 404

    with pytest.raises(HTTPException) as browser_err:
        quota_app.disable_browser(9999)
    assert browser_err.value.status_code == 404

    # 7. Management HTML page renders unified toggle UI & FastAPI routes registered
    page = quota_app.manage_page()
    assert page.status_code == 200
    assert "统一开关管理" in page.body.decode("utf-8")
    route_paths = {getattr(r, "path", "") for r in quota_app.app.routes}
    for expected_path in (
        "/manage",
        "/v1/quota/manage",
        "/v1/quota/control",
        "/v1/quota/control/reset",
        "/v1/quota/collect",
        "/v1/quota/targets/x",
        "/v1/quota/targets/{target_id}",
        "/v1/quota/targets/{target_id}/enable",
        "/v1/quota/targets/{target_id}/disable",
        "/v1/quota/browsers/{port}/enable",
        "/v1/quota/browsers/{port}/disable",
        "/v1/quota/monitor/enable",
        "/v1/quota/monitor/disable",
    ):
        assert expected_path in route_paths


def test_multiple_x_watch_accounts_and_dynamic_add_delete(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    profile_dir = tmp_path / "profiles"
    data_dir.mkdir()
    profile_dir.mkdir()
    monkeypatch.setattr(quota_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(quota_app, "PROFILE_DIR", profile_dir)
    monkeypatch.setattr(quota_app, "DB_PATH", data_dir / "quota.sqlite3")
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", data_dir / "screenshots")
    monkeypatch.setattr(quota_app, "ENABLE_FILE", data_dir / "ATTACH_ENABLED")
    monkeypatch.setattr(quota_app, "_cdp_ready", lambda port=9224: True)
    monkeypatch.setattr(quota_app, "is_browser_running", lambda port: True)
    monkeypatch.setattr(quota_app, "close_target_tabs_via_cdp", lambda *args, **kwargs: 1)

    # 1. Comma-separated X handles resolve into distinct targets & browser startup URLs
    accounts = resolve_accounts(x_account="thsottiaux, @_mohansolo", include_claude=False)
    assert [a["id"] for a in accounts] == ["codex", "x-thsottiaux", "x-_mohansolo"]
    instances = get_chrome_instances(accounts, "/data/profiles")
    assert len(instances) == 1
    assert "https://x.com/thsottiaux" in instances[0]["urls"]
    assert "https://x.com/_mohansolo" in instances[0]["urls"]

    # 2. Tab URL matching strictly isolates multiple X handles
    t_tibo = {"id": "x-thsottiaux", "kind": "x", "account": "thsottiaux"}
    t_varun = {"id": "x-_mohansolo", "kind": "x", "account": "_mohansolo"}
    assert quota_browser.url_matches_target("https://x.com/thsottiaux", t_tibo) is True
    assert quota_browser.url_matches_target("https://x.com/_mohansolo", t_tibo) is False
    assert quota_browser.url_matches_target("https://x.com/_mohansolo/status/123", t_varun) is True
    assert quota_browser.url_matches_target("https://x.com/_mohansolo_fake", t_varun) is False

    # 3. Dynamic add / disable / delete custom X watch via API
    added = quota_app.add_x_watch_target(
        quota_app.AddXTargetRequest(handle="https://x.com/_mohansolo", name="Varun Mohan (AGY)", cdp_port=9224)
    )
    assert added["ok"] is True
    assert added["target_id"] == "x-_mohansolo"
    targets = {t["id"]: t for t in added["control"]["targets"]}
    assert targets["x-_mohansolo"]["is_custom"] is True
    assert targets["x-_mohansolo"]["name"] == "Varun Mohan (AGY)"

    # Resetting overrides keeps custom added watch target intact
    reset_resp = quota_app.reset_control_overrides()
    assert any(t["id"] == "x-_mohansolo" for t in reset_resp["control"]["targets"])

    # Watch segments and card rendering use target-specific handle and custom title
    card = quota_app.build_quota_card({
        "provider": "x-_mohansolo",
        "status": "healthy",
        "fields": {"account": "_mohansolo", "posts": []},
    })
    assert card["title"] == "Varun Mohan (AGY) (@_mohansolo)"
    segs = quota_app._watch_segments({
        "provider": "x-_mohansolo",
        "status": "healthy",
        "fields": {"account": "_mohansolo", "posts": []},
    })
    assert "@_mohansolo" in segs[0]["text"]

    # Built-in target cannot be deleted; custom target can be deleted
    with pytest.raises(HTTPException) as del_builtin:
        quota_app.delete_custom_target("codex")
    assert del_builtin.value.status_code == 400

    deleted = quota_app.delete_custom_target("x-_mohansolo")
    assert deleted["ok"] is True
    assert not any(t["id"] == "x-_mohansolo" for t in deleted["control"]["targets"])
