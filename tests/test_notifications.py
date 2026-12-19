import asyncio
import io
import json
import urllib.error

from quota_monitor import app as quota_app


def _setup_tmp_db(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(quota_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(quota_app, "DB_PATH", data_dir / "quota.sqlite3")
    monkeypatch.setattr(quota_app, "SCREENSHOT_DIR", data_dir / "screenshots")
    return data_dir


def test_notify_persists_sent_log_without_base64_or_token(tmp_path, monkeypatch):
    data_dir = _setup_tmp_db(tmp_path, monkeypatch)
    monkeypatch.setenv("NOTIFY_ENDPOINT", "http://127.0.0.1:18020/v1/internal/notify/send")
    monkeypatch.setenv("NOTIFY_SOURCE_TOKEN", "super-secret-token-value")

    shot = data_dir / "x-thsottiaux-1796197355.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-payload")

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return b'{"delivered":true}'

    monkeypatch.setattr(quota_app.urllib.request, "urlopen", lambda req, timeout=20: _FakeResp())

    asyncio.run(
        quota_app._notify(
            "quota.x_post",
            "@thsottiaux 发布重置相关动态",
            subtitle="发布于 12/19 13:41 · SGT",
            level="warn",
            tags=[{"text": "重置预告", "color": "orange"}],
            segments=[
                {"kind": "text", "text": "OK fine. Reset landing tomorrow by 4pm PST."},
                {"kind": "text", "text": "新加坡时间：最迟 12/20 08:00 重置"},
            ],
            screenshot_paths=[shot],
            dedup_key="quota:x_post:thsottiaux:2134162240869916889",
        )
    )

    assert any(getattr(r, "path", None) == "/v1/quota/notifications" for r in quota_app.app.routes)
    body = quota_app.list_notifications(limit=10)
    assert body["count"] == 1
    entry = body["notifications"][0]
    assert entry["event"] == "quota.x_post"
    assert entry["status"] == "sent"
    assert entry["http_status"] == 200
    assert entry["response_excerpt"] == '{"delivered":true}'
    assert entry["error"] == ""
    assert entry["dedup_key"] == "quota:x_post:thsottiaux:2134162240869916889"

    serialized = json.dumps(entry, ensure_ascii=False)
    assert "super-secret-token-value" not in serialized
    assert "18020" not in serialized
    assert "png_base64" not in serialized
    assert entry["payload"]["images"] == [{"ref": "screen-0", "caption": "@thsottiaux 截图", "bytes": 24}]
    assert any(s.get("text") == "新加坡时间：最迟 12/20 08:00 重置" for s in entry["payload"]["segments"])


def test_notify_persists_http_error_network_error_and_skipped(tmp_path, monkeypatch):
    _setup_tmp_db(tmp_path, monkeypatch)

    # 1. Skipped when unconfigured
    monkeypatch.delenv("NOTIFY_ENDPOINT", raising=False)
    monkeypatch.delenv("NOTIFY_SOURCE_TOKEN", raising=False)
    asyncio.run(
        quota_app._notify(
            "quota.daily_report",
            "额度日报",
            segments=[{"kind": "text", "text": "hello"}],
            dedup_key="quota:daily:skip",
        )
    )

    # 2. HTTP error
    monkeypatch.setenv("NOTIFY_ENDPOINT", "http://127.0.0.1:18020/send")
    monkeypatch.setenv("NOTIFY_SOURCE_TOKEN", "tok")

    def raise_http_error(req, timeout=20):
        raise urllib.error.HTTPError(
            req.full_url, 422, "Unprocessable Entity", hdrs=None, fp=io.BytesIO(b'{"detail":"too many tags"}')
        )

    monkeypatch.setattr(quota_app.urllib.request, "urlopen", raise_http_error)
    asyncio.run(quota_app._notify("quota.daily_report", "额度日报", dedup_key="quota:daily:422"))

    # 3. Network error
    def raise_net_error(req, timeout=20):
        raise TimeoutError("timed out")

    monkeypatch.setattr(quota_app.urllib.request, "urlopen", raise_net_error)
    asyncio.run(quota_app._notify("quota.x_post", "X 动态", dedup_key="quota:x:timeout"))

    all_resp = quota_app.list_notifications(limit=10)
    assert [n["dedup_key"] for n in all_resp["notifications"]] == [
        "quota:x:timeout",
        "quota:daily:422",
        "quota:daily:skip",
    ]
    assert all_resp["notifications"][0]["status"] == "failed"
    assert all_resp["notifications"][0]["http_status"] is None
    assert "TimeoutError" in all_resp["notifications"][0]["error"]

    assert all_resp["notifications"][1]["status"] == "failed"
    assert all_resp["notifications"][1]["http_status"] == 422
    assert "too many tags" in all_resp["notifications"][1]["response_excerpt"]

    assert all_resp["notifications"][2]["status"] == "skipped"
    assert all_resp["notifications"][2]["error"] == "notify_not_configured"

    # Filtering by event and status
    failed_daily = quota_app.list_notifications(event="quota.daily_report", status="failed")
    assert failed_daily["count"] == 1
    assert failed_daily["notifications"][0]["dedup_key"] == "quota:daily:422"
