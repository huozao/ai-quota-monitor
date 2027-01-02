from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse
from patchright.async_api import async_playwright
from pydantic import BaseModel

from .browser import (
    close_target_tabs_via_cdp,
    is_browser_running,
    resolve_runtime_topology,
    start_browser_instance,
    stop_browser_instance,
    url_matches_target,
)
from .chart import generate_multi_series_trend_chart, generate_weekly_trend_chart
from .translate import get_cached, set_cached, translate_text
from .core import (
    agy_quota_sections,
    alertable_posts,
    claude_reset_sections,
    codex_reset_sections,
    event_key,
    countdown_label,
    gemini_reset_sections,
    get_meta,
    limit_reset_candidate,
    load_control_state,
    make_x_target,
    normalize_reset,
    normalize_x_handle,
    is_reset_post,
    parse_x_accounts,
    percent,
    post_id,
    pick_report_slot,
    provider_kind,
    record_event_once,
    resolve_accounts,
    save_control_state,
    set_meta,
    third_party_weekly_reset_candidate,
    weekly_reset_candidate,
)

LOG = logging.getLogger("quota-monitor")
DATA_DIR = Path(os.getenv("QUOTA_DATA_DIR", "/app/quota_data"))
PROFILE_DIR = Path(os.getenv("QUOTA_PROFILE_DIR", "/app/quota_browser_data"))
ENABLE_FILE = DATA_DIR / "ATTACH_ENABLED"
DB_PATH = DATA_DIR / "quota.sqlite3"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
POLL_MIN = float(os.getenv("QUOTA_POLL_MINUTES_MIN", "20"))
POLL_MAX = float(os.getenv("QUOTA_POLL_MINUTES_MAX", "30"))
PAGE_SETTLE_SECONDS = float(os.getenv("QUOTA_PAGE_SETTLE_SECONDS", "5"))
SCREENSHOT_TIMEOUT_MS = int(float(os.getenv("QUOTA_SCREENSHOT_TIMEOUT_SECONDS", "15")) * 1000)
try:
    RETENTION_DAYS = max(1, int(os.getenv("QUOTA_RETENTION_DAYS", "7")))
except ValueError:
    RETENTION_DAYS = 7
PAGE_HIBERNATE = os.getenv("QUOTA_PAGE_HIBERNATE", "true").strip().lower() in ("true", "1", "yes")
# 容器跑在 UTC（页面也就按 UTC 渲染），但卡片和报表时刻都按这个时区走。
# 值的判定一律用归一化后的绝对时间，展示时区只决定「几点算早报」和文案怎么写。
DISPLAY_TZ = os.getenv("QUOTA_DISPLAY_TZ", "Asia/Singapore")
TZ_LABEL = os.getenv("QUOTA_TZ_LABEL", "SGT")
PUBLIC_API_PREFIX = os.getenv("QUOTA_PUBLIC_API_PREFIX", "/console/quota/api").rstrip("/")
PUBLIC_LINK = os.getenv("QUOTA_PUBLIC_LINK", "")

PROVIDERS = {
    "codex": "https://chatgpt.com/codex/cloud/settings/usage",
    "claude": "https://claude.ai/settings/usage",
}

# 额度页之外的观察位：支持单个或逗号分隔多个 X 账号。
# 置空即关闭该采集。provider 名是 "x-<账号>"，与额度 provider 分开存、分开渲染。
_X_ACCOUNTS = parse_x_accounts(os.getenv("QUOTA_X_ACCOUNTS") or os.getenv("QUOTA_X_ACCOUNT", "thsottiaux"))
X_ACCOUNT = _X_ACCOUNTS[0] if _X_ACCOUNTS else ""
X_PROVIDER = f"x-{X_ACCOUNT}" if X_ACCOUNT else ""
X_URL = f"https://x.com/{X_ACCOUNT}" if X_ACCOUNT else ""
X_POST_LIMIT = 8
# 只有命中关键词的新帖才推送；其余照样入库、在看板上看得到。该账号发帖很杂（玩梗贴占多数），
# 全推等于把告警变成时间线。
X_KEYWORDS = tuple(
    word.strip().lower()
    for word in os.getenv("QUOTA_X_KEYWORDS", "reset,limit,quota,credit").split(",")
    if word.strip()
)
# ⚠️ 首次上线时时间线上全是旧帖，没有这道年龄闸门会一次性推出一串历史告警。
X_MAX_AGE_HOURS = float(os.getenv("QUOTA_X_MAX_AGE_HOURS", "24"))
# 时间线是虚拟列表，reload 之后要等它自己渲染出来；页面框架先到、帖子后到。
X_POST_WAIT_MS = int(float(os.getenv("QUOTA_X_POST_WAIT_SECONDS", "15")) * 1000)
X_SCREENSHOT_PADDING_PX = 40
X_SCREENSHOT_MAX_HEIGHT_PX = 3000

app = FastAPI(title="quota-monitor", version="0.1.0")
_task: asyncio.Task[None] | None = None
_main_loop: asyncio.AbstractEventLoop | None = None
_stop = asyncio.Event()
_wake_event = asyncio.Event()
_last_cycle_progress: float = 0.0
MANAGE_HTML_PATH = Path(__file__).with_name("manage.html")


def _trigger_wake() -> None:
    """线程安全地唤醒后台采集循环（兼容同步路由线程池调用）。"""
    if _main_loop is not None and not _main_loop.is_closed():
        _main_loop.call_soon_threadsafe(_wake_event.set)
    else:
        _wake_event.set()


def _setup_subreaper() -> None:
    """在 Linux 下将当前进程设为子进程收割者（subreaper）。

    注意：绝不直接安装覆盖全局 SIGCHLD 信号处理器，否则会破坏 asyncio 内部子进程监视器
    （Child Watcher）对 Playwright 等子进程的生命周期监听与退出状态回收。
    孤儿僵尸进程由循环间隙调用的 reap_zombies() 安全收割。
    """
    try:
        import ctypes

        prctl = getattr(ctypes.CDLL(None), "prctl", None)
        if prctl is not None:
            # PR_SET_CHILD_SUBREAPER = 36
            prctl(36, 1, 0, 0, 0)
    except Exception:
        pass


def reap_zombies() -> None:
    """安全收割孤儿僵尸进程，不破坏 asyncio 的全局 SIGCHLD 监听器。"""
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid <= 0:
                break
    except (ChildProcessError, OSError):
        pass


_setup_subreaper()


async def _purge_page_memory(page: Any) -> None:
    """采集完成后主动触发 V8 垃圾回收并清除未使用的 Native 内存缓存，避免长存标签页内存膨胀。"""
    context = getattr(page, "context", None)
    if context is None or not hasattr(context, "new_cdp_session"):
        return
    try:
        session = await context.new_cdp_session(page)
        await session.send("HeapProfiler.collectGarbage")
        await session.send("Memory.forciblyPurgeJavaScriptMemory")
        await session.detach()
    except Exception:
        pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cdp_ready(port: int = 9224) -> bool:
    """Return whether the dedicated Chrome CDP endpoint is accepting reads."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001 - health checks must fail closed
        return False


def _db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS captures (
          id INTEGER PRIMARY KEY, provider TEXT NOT NULL, captured_at TEXT NOT NULL,
          url TEXT NOT NULL, text TEXT NOT NULL, fields_json TEXT NOT NULL,
          status TEXT NOT NULL, confidence REAL NOT NULL, screenshot_path TEXT,
          screenshot_sha256 TEXT, error TEXT, reset_key TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notifications (
          id INTEGER PRIMARY KEY,
          sent_at TEXT NOT NULL,
          event TEXT NOT NULL,
          level TEXT NOT NULL,
          dedup_key TEXT NOT NULL,
          title TEXT NOT NULL,
          subtitle TEXT NOT NULL,
          summary TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          status TEXT NOT NULL,
          http_status INTEGER,
          response_excerpt TEXT NOT NULL,
          error TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_sent_at ON notifications(sent_at)"
    )
    conn.commit()
    return conn


def _prune_expired(conn: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """删除超过保留期的采集记录、截图及通知日志，避免历史卷无限增长。"""
    moment = now or datetime.now(timezone.utc)
    cutoff = (moment.astimezone(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
    rows = conn.execute(
        "SELECT id, screenshot_path FROM captures WHERE captured_at < ?", (cutoff,)
    ).fetchall()
    screenshot_root = SCREENSHOT_DIR.resolve()
    for row in rows:
        raw_path = row["screenshot_path"]
        if not raw_path:
            continue
        try:
            path = Path(raw_path).resolve()
            if path.parent == screenshot_root and path.is_file():
                path.unlink()
        except OSError:
            LOG.warning("failed to remove expired screenshot capture_id=%s", row["id"])
    if rows:
        conn.execute("DELETE FROM captures WHERE captured_at < ?", (cutoff,))
    notif_deleted = conn.execute(
        "DELETE FROM notifications WHERE sent_at < ?", (cutoff,)
    ).rowcount
    if rows or notif_deleted:
        conn.commit()
    return len(rows)


def _record_notification(
    *,
    event: str,
    level: str,
    dedup_key: str,
    title: str,
    subtitle: str,
    summary: str,
    log_payload: dict[str, Any],
    status: str,
    http_status: int | None = None,
    response_excerpt: str = "",
    error: str = "",
    sent_at: str | None = None,
) -> None:
    """持久化飞书通知摘要（不含截图 base64 与凭据），便于事后复查。"""
    try:
        conn = _db()
        try:
            conn.execute(
                """INSERT INTO notifications(
                  sent_at, event, level, dedup_key, title, subtitle, summary,
                  payload_json, status, http_status, response_excerpt, error
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sent_at or _utc_now(),
                    event,
                    level,
                    dedup_key,
                    title,
                    subtitle,
                    summary,
                    json.dumps(log_payload, ensure_ascii=False),
                    status,
                    http_status,
                    response_excerpt[:500],
                    error[:500],
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        LOG.warning("failed to persist notification log event=%s reason=%s", event, type(exc).__name__)


def _serialize_notification_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        payload = {}
    return {
        "id": row["id"],
        "sent_at": row["sent_at"],
        "event": row["event"],
        "level": row["level"],
        "dedup_key": row["dedup_key"],
        "title": row["title"],
        "subtitle": row["subtitle"],
        "summary": row["summary"],
        "status": row["status"],
        "http_status": row["http_status"],
        "response_excerpt": row["response_excerpt"],
        "error": row["error"],
        "payload": payload,
    }


def _parse(provider: str, text: str) -> tuple[dict[str, Any], float, str]:
    """保守解析：页面结构变化时保留原文和截图，不把未知内容当成零额度。"""
    lowered = text.lower()
    if any(x in lowered for x in (
        "security verification",
        "verify you are not a bot",
        "cloudflare",
        "turnstile",
        "just a moment",
        "challenge-running",
        "attention required",
        "access denied",
        "robot or human",
        "human verification",
        "verify that you are human",
        "unusual traffic",
    )):
        return {}, 0.0, "blocked"
    # 登录态检测需避免将已处于设置/额度页面内部的历史会话标题（如「登录失败排查」）误判为未登录
    is_usage_view = any(x in lowered for x in (
        "your usage", "plan limits", "usage limits", "current usage",
        "log out", "sign out", "用量限额", "当前用量", "每周限额",
        "gemini models", "weekly limit remaining", "five hour limit remaining",
        "usage settings loaded", "manage your plan, model quota",
    ))
    if not is_usage_view and any(x in lowered for x in (
        "log in to ", "sign in to ", "log in with ", "sign in with ", "please log in", "please sign in",
        "sign up or log in", "enter your email", "welcome back", "choose an account",
        "请登录", "请先登录", "登录以继续", "登录以使用", "立即登录", "选择账号",
    )):
        return {}, 0.0, "auth_required"
    if any(x in lowered for x in (
        "loading usage data", "loading usage...", "loading data",
        "loading usage settings", "loading settings",
    )):
        return {}, 0.0, "loading"
    if provider_kind(provider) == "agy":
        fields: dict[str, Any] = {}
        sections = agy_quota_sections(text)
        g_buckets = sections.get("gemini") or {}
        tp_buckets = sections.get("third_party") or {}

        g_5h = g_buckets.get("five_hour") or {}
        g_week = g_buckets.get("weekly") or {}
        if g_5h.get("remaining"):
            rem = str(g_5h["remaining"]).strip()
            fields["remaining"] = rem
            try:
                fields["used"] = f"{100.0 - float(rem.replace(',', '').rstrip('%')):g}%"
            except ValueError:
                pass
            fields["unit"] = "%"
            fields["window"] = "5-hour"
        if g_5h.get("reset_at"):
            fields["reset_at"] = g_5h["reset_at"]

        if g_week.get("remaining"):
            w_rem = str(g_week["remaining"]).strip()
            fields["weekly_remaining"] = w_rem
            try:
                fields["weekly_used_percent"] = f"{100.0 - float(w_rem.replace(',', '').rstrip('%')):g}%"
            except ValueError:
                pass
        if g_week.get("reset_at"):
            fields["weekly_reset_at"] = g_week["reset_at"]

        tp_5h = tp_buckets.get("five_hour") or {}
        tp_week = tp_buckets.get("weekly") or {}
        if tp_5h.get("remaining"):
            t_rem = str(tp_5h["remaining"]).strip()
            fields["third_party_remaining"] = t_rem
            try:
                fields["third_party_used"] = f"{100.0 - float(t_rem.replace(',', '').rstrip('%')):g}%"
            except ValueError:
                pass
        if tp_5h.get("reset_at"):
            fields["third_party_reset_at"] = tp_5h["reset_at"]

        if tp_week.get("remaining"):
            tw_rem = str(tp_week["remaining"]).strip()
            fields["third_party_weekly_remaining"] = tw_rem
            try:
                fields["third_party_weekly_used_percent"] = f"{100.0 - float(tw_rem.replace(',', '').rstrip('%')):g}%"
            except ValueError:
                pass
        if tp_week.get("reset_at"):
            fields["third_party_weekly_reset_at"] = tp_week["reset_at"]

        if sections.get("plan"):
            fields["plan"] = sections["plan"]

        has_quota = bool(
            fields.get("remaining")
            or fields.get("weekly_remaining")
            or fields.get("third_party_remaining")
            or fields.get("third_party_weekly_remaining")
        )
        if not has_quota:
            stripped_text = text.strip()
            if (
                len(stripped_text) < 40
                or any(x in lowered for x in ("loading", "正在加载", "general settings loaded"))
                or ("manage your plan, model quota" in lowered and "%" not in stripped_text)
            ):
                return fields, 0.2, "loading"
            return fields, 0.3 if fields else 0.0, "partial" if fields else "schema_changed"
        return fields, min(1.0, 0.5 + 0.08 * len(fields)), "healthy"
    if provider_kind(provider) == "gemini":
        fields: dict[str, Any] = {}
        used_pat = r"(?:(?:used|已使用|已用)\s*[:：]?\s*([\d,.]+\s*%)|([\d,.]+\s*%)\s*(?:used|已使用|已用))"
        remaining_pat = r"(?:(?:remaining|left|剩余)\s*[:：]?\s*([\d,.]+\s*%)|([\d,.]+\s*%)\s*(?:remaining|left|剩余))"

        sections = gemini_reset_sections(text)
        session_block = sections.get("blocks", {}).get("session", "")
        weekly_block = sections.get("blocks", {}).get("weekly", "")

        if session_block:
            s_used_m = re.search(used_pat, session_block, flags=re.I)
            s_rem_m = re.search(remaining_pat, session_block, flags=re.I)
            if s_used_m:
                used_str = (s_used_m.group(1) or s_used_m.group(2)).strip()
                fields["used"] = used_str
                try:
                    val = float(used_str.replace(",", "").rstrip("%").strip())
                    fields["remaining"] = f"{100.0 - val:g}%"
                except ValueError:
                    pass
                fields["unit"] = "%"
                fields["window"] = "当前用量"
            elif s_rem_m:
                rem_str = (s_rem_m.group(1) or s_rem_m.group(2)).strip()
                fields["remaining"] = rem_str
                try:
                    val = float(rem_str.replace(",", "").rstrip("%").strip())
                    fields["used"] = f"{100.0 - val:g}%"
                except ValueError:
                    pass
                fields["unit"] = "%"
                fields["window"] = "当前用量"

        if weekly_block:
            w_used_m = re.search(used_pat, weekly_block, flags=re.I)
            w_rem_m = re.search(remaining_pat, weekly_block, flags=re.I)
            if w_used_m:
                w_used_str = (w_used_m.group(1) or w_used_m.group(2)).strip()
                fields["weekly_used_percent"] = w_used_str
                try:
                    val = float(w_used_str.replace(",", "").rstrip("%").strip())
                    fields["weekly_remaining"] = f"{100.0 - val:g}%"
                except ValueError:
                    pass
            elif w_rem_m:
                w_rem_str = (w_rem_m.group(1) or w_rem_m.group(2)).strip()
                fields["weekly_remaining"] = w_rem_str
                try:
                    val = float(w_rem_str.replace(",", "").rstrip("%").strip())
                    fields["weekly_used_percent"] = f"{100.0 - val:g}%"
                except ValueError:
                    pass

        if sections.get("session_reset"):
            fields["reset_at"] = sections["session_reset"]
        if sections.get("weekly_reset"):
            fields["weekly_reset_at"] = sections["weekly_reset"]

        for raw_line in text.splitlines()[:12]:
            stripped_line = raw_line.strip().upper()
            if stripped_line in ("PRO", "ULTRA", "AI PRO", "AI ULTRA", "PLUS"):
                fields["plan"] = stripped_line
                break

        has_quota = bool(fields.get("remaining") or fields.get("weekly_remaining"))
        if not has_quota:
            stripped_text = text.strip()
            if (
                len(stripped_text) < 30
                or any(x in lowered for x in ("loading", "正在加载", "加载中"))
                or (
                    any(x in lowered for x in ("用量限额", "usage limits"))
                    and "%" not in stripped_text
                )
            ):
                return fields, 0.2, "loading"
            return fields, 0.3 if fields else 0.0, "partial" if fields else "schema_changed"
        return fields, min(1.0, 0.55 + 0.1 * len(fields)), "healthy"
    if provider_kind(provider) == "codex":
        fields: dict[str, Any] = {}
        # 重置时间按小节边界取。页面在某个窗口还没用满时不渲染该窗口的 Resets 行，
        # 全页第一条 Resets 因此可能属于任何一个窗口。
        resets = codex_reset_sections(text)
        five_block = resets.get("blocks", {}).get("five_hour", "")
        weekly_block = resets.get("blocks", {}).get("weekly", "")
        monthly_block = resets.get("blocks", {}).get("monthly", "")

        # 优先从小节块中提取剩余额度（支持 100% remaining 与 100% left）；若小节未锚定则全页正则容错回退
        five_hour = re.search(r"([\d,.]+\s*%)\s*(?:remaining|left)", five_block, flags=re.I) if five_block else None
        if not five_hour:
            five_hour = None if monthly_block else re.search(
                r"5[\s-]*hour(?:\s*usage)?\s*limit.*?([\d,.]+\s*%)\s*(?:remaining|left)",
                text,
                flags=re.I | re.S,
            )

        weekly = re.search(r"([\d,.]+\s*%)\s*(?:remaining|left)", weekly_block, flags=re.I) if weekly_block else None
        if not weekly:
            weekly = None if monthly_block else re.search(
                r"weekly(?:\s*usage)?\s*limit.*?([\d,.]+\s*%)\s*(?:remaining|left)",
                text,
                flags=re.I | re.S,
            )

        monthly = re.search(r"([\d,.]+\s*%)\s*(?:remaining|left)", monthly_block, flags=re.I) if monthly_block else None

        # Credits 提取：支持「credits remaining 0」以及「748 credits remaining」
        credits = re.search(
            r"(?:credits\s*remaining\s*([\d,.]+)|([\d,.]+)\s*credits\s*remaining)",
            text,
            flags=re.I,
        )
        if five_hour:
            remaining = five_hour.group(1).strip()
            try:
                used = f"{100.0 - float(remaining.rstrip('%')):g}%"
            except ValueError:
                used = None
            fields.update({"remaining": remaining, "window": "5-hour", "limit": "100%"})
            if used is not None:
                fields["used"] = used
        if weekly:
            fields["weekly_remaining"] = weekly.group(1).strip()
            try:
                fields["weekly_used_percent"] = f"{100.0 - float(fields['weekly_remaining'].rstrip('%')):g}%"
            except ValueError:
                pass
        if monthly:
            fields["monthly_remaining"] = monthly.group(1).strip()
            try:
                fields["monthly_used_percent"] = f"{100.0 - float(fields['monthly_remaining'].rstrip('%')):g}%"
            except ValueError:
                pass
            if not (five_hour or weekly):
                fields["window"] = "monthly"
        if credits:
            fields["credits_remaining"] = (credits.group(1) or credits.group(2)).strip()
        # ⚠️ 该写法自 2026-09-07 起改正：此前把周重置时间同时写进 reset_at，看板「5 小时
        # 限额」格子于是显示的是周重置时间，读起来像 5 小时窗口要等到那一刻。
        if resets["five_hour_reset"]:
            fields["reset_at"] = resets["five_hour_reset"]
        if resets["weekly_reset"]:
            fields["weekly_reset_at"] = resets["weekly_reset"]
        if resets["monthly_reset"]:
            fields["monthly_reset_at"] = resets["monthly_reset"]
        resets_pos = text.lower().find("usage limit resets")
        if resets_pos >= 0:
            resets_section = text[resets_pos:]
            avail_match = re.search(r"available\s*[:：]?\s*(\d+)|(\d+)\s+available", resets_section, flags=re.I)
            if avail_match:
                fields["resets_available"] = int(avail_match.group(1) or avail_match.group(2))
            else:
                fields["resets_available"] = 0
            exp_match = re.search(
                r"expires\s+(?:on\s+|at\s+)?([A-Za-z]{3,9}\s+\d{1,2}(?:,\s*\d{4})?(?:,?\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?)",
                resets_section,
                flags=re.I,
            )
            if exp_match:
                fields["resets_expires_at"] = exp_match.group(1).strip().rstrip(".")
            else:
                line_match = re.search(r"expires\s+(?:on\s+|at\s+)?([^\n]{1,80})", resets_section, flags=re.I)
                if line_match:
                    fields["resets_expires_at"] = line_match.group(1).strip().rstrip(".")
            type_match = re.search(r"((?:full|weekly|5[\s-]*hour)\s*reset[^\n]*)", resets_section, flags=re.I)
            if type_match:
                fields["resets_type"] = type_match.group(1).strip()
        if not (five_hour or weekly or monthly):
            status = "loading" if any(x in lowered for x in ("loading", "loading settings", "loading usage")) else "partial"
            return fields, 0.3, status
        return fields, min(1.0, 0.6 + 0.1 * len(fields)) if fields else 0.0, "healthy" if fields else "schema_changed"
    fields: dict[str, Any] = {}
    used_pat = r"(?:(?:used|已用)\s*[:：]?\s*([\d,.]+\s*%?)|([\d,.]+\s*%?)\s*(?:used|已用))"
    remaining_pat = r"(?:(?:remaining|left|剩余)\s*[:：]?\s*([\d,.]+\s*%?)|([\d,.]+\s*%?)\s*(?:remaining|left|剩余))"

    # 重置时间与小节分段：全页第一条 Resets 在会话未开始时属于周额度块，第二条属于 credits
    sections = claude_reset_sections(text)
    session_block = sections.get("blocks", {}).get("session", "")
    weekly_block = sections.get("blocks", {}).get("weekly", "")

    # 1. 会话额度（5-hour window）：优先从小节块解析，无小节时全页回退
    session_target = session_block if session_block else text
    session_used_m = re.search(used_pat, session_target, flags=re.I)
    session_rem_m = re.search(remaining_pat, session_target, flags=re.I)
    if session_used_m:
        used_str = (session_used_m.group(1) or session_used_m.group(2)).strip()
        fields["used"] = used_str
        try:
            val = float(used_str.rstrip("%"))
            fields["remaining"] = f"{100.0 - val:g}%"
        except ValueError:
            pass
        fields["unit"] = "%"
        fields["window"] = "5-hour session"
    elif session_rem_m:
        rem_str = (session_rem_m.group(1) or session_rem_m.group(2)).strip()
        fields["remaining"] = rem_str
        try:
            val = float(rem_str.rstrip("%"))
            fields["used"] = f"{100.0 - val:g}%"
        except ValueError:
            pass
        fields["unit"] = "%"
        fields["window"] = "5-hour session"

    # 2. 周额度（Weekly limit）：从小节块解析周使用百分比与剩余百分比
    if weekly_block:
        weekly_used_m = re.search(used_pat, weekly_block, flags=re.I)
        weekly_rem_m = re.search(remaining_pat, weekly_block, flags=re.I)
        if weekly_used_m:
            w_used_str = (weekly_used_m.group(1) or weekly_used_m.group(2)).strip()
            fields["weekly_used_percent"] = w_used_str
            try:
                val = float(w_used_str.rstrip("%"))
                fields["weekly_remaining"] = f"{100.0 - val:g}%"
            except ValueError:
                pass
        elif weekly_rem_m:
            w_rem_str = (weekly_rem_m.group(1) or weekly_rem_m.group(2)).strip()
            fields["weekly_remaining"] = w_rem_str
            try:
                val = float(w_rem_str.rstrip("%"))
                fields["weekly_used_percent"] = f"{100.0 - val:g}%"
            except ValueError:
                pass

    if sections.get("session_reset"):
        fields["reset_at"] = sections["session_reset"]
    if sections.get("weekly_reset"):
        fields["weekly_reset_at"] = sections["weekly_reset"]
    if sections.get("session_idle"):
        fields["session_state"] = "idle"
    confidence = min(1.0, 0.35 + 0.25 * len(fields))
    status = "healthy" if fields else "schema_changed"
    if provider_kind(provider) == "codex" and "usage" in lowered and fields:
        confidence = min(1.0, confidence + 0.1)
    return fields, confidence, status


# X 的新旧页面都按独立帖子节点提取。外层帖子的正文、时间与永久链接不能从引用卡片借用。
# X 也会在 role=article 帖子内用 article role=none 包正文，该容器不单独划分帖子。
POST_SELECTOR = ":is(article:not([role='none'], [role='presentation']), [role='article'], [data-testid='tweet'])"
_POST_JS = r"""
els => {
  const selector = POST_SELECTOR;
  const quoteSelector = ':is([role="link"]:has(' + selector + '), [data-testid="quoteTweet"], .embedded-tweet)';
  const ownedBy = (el, css) => [...el.querySelectorAll(css)].filter(node =>
    node.closest(selector) === el && !el.contains(node.closest(quoteSelector)));
  const postLink = el => {
    const owned = css => ownedBy(el, css);
    const links = owned('a[href*="/status/"]').flatMap(anchor => {
      const href = anchor.getAttribute('href');
      if (!URL.canParse(href, 'https://x.com')) return [];
      const url = new URL(href, 'https://x.com');
      const match = url.pathname.match(/^\/([a-z0-9_]+)\/status\/(\d{1,19})\/?$/i);
      if (url.protocol !== 'https:' || !/^(?:(?:www|mobile)\.)?(?:x|twitter)\.com$/.test(url.hostname)
          || !match) return [];
      return [{ handle: match[1], id: match[2], time: anchor.querySelector('time[datetime]') }];
    });
    return links.find(item => item.time) || links[0];
  };
  const postUrl = link => 'https://x.com/' + link.handle + '/status/' + link.id;
  const postText = el => {
    const candidates = ["[data-testid='tweetText']", ".whitespace-pre-wrap", "[lang][dir='auto']"];
    for (const css of candidates) {
      const text = ownedBy(el, css)
        .map(node => node.innerText?.trim() || node.textContent?.trim())
        .find(Boolean);
      if (text) return text.slice(0, 600);
    }
    return '';
  };
  const posts = new Map();
  for (const el of els) {
    if (el.parentElement?.closest(selector)) continue;
    const link = postLink(el);
    if (!link || posts.has(link.id)) continue;
    const quote = el.querySelector(quoteSelector + ' ' + selector);
    const quotedLink = quote ? postLink(quote) : null;
    const quotedText = quotedLink ? postText(quote) : '';
    const mediaNodes = ownedBy(el,
      'video, [data-testid="videoPlayer"], [data-testid="tweetPhoto"], img[src*="pbs.twimg.com/media/"]');
    const path = '/' + link.handle + '/status/' + link.id + '/';
    const hasLinkedMedia = ownedBy(el, 'a[href*="/status/"]').some(anchor =>
      ['photo/', 'video/'].some(kind => anchor.getAttribute('href').startsWith(path + kind))
      && anchor.querySelector('img, video'));
    posts.set(link.id, {
      url: postUrl(link),
      posted_at: link.time?.getAttribute('datetime') || '',
      author: '@' + link.handle,
      text: postText(el),
      has_media: mediaNodes.length > 0 || hasLinkedMedia,
      quoted_post: quotedText
        ? { url: postUrl(quotedLink), author: '@' + quotedLink.handle, text: quotedText }
        : null,
    });
    if (posts.size >= LIMIT) break;
  }
  return [...posts.values()];
}
"""


def _post_timestamp(post_id_value: str) -> str:
    """Recover a modern X Snowflake timestamp when the DOM only has a date label."""
    if not re.fullmatch(r"[1-9]\d{16,18}", post_id_value) or int(post_id_value) >= 1 << 63:
        return ""
    timestamp_ms = (int(post_id_value) >> 22) + 1_288_834_974_657
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()


_SENTENCE_SPLIT = re.compile(r"(?:[.!?](?=\s|$)|[\n;])+")
_RESET_KEYWORD = re.compile(r"\breset(?:s|ting)?\b", re.I)
_RESET_CONTINUATION_CUE = re.compile(
    r"\b(?:land(?:s|ing)?|drop(?:s|ping)?|roll(?:s|ing)?\s+out|go(?:es|ing)?\s+live|"
    r"live|ready|available|hit(?:s|ting)?|arriv(?:e|es|ing)|eta)\b",
    re.I,
)
_NON_RESET_EVENT_CUE = re.compile(
    r"\b(?:meeting|livestream|live\s*stream|stream|podcast|webinar|demo|keynote|ama|talk|call|office\s+hours)\b",
    re.I,
)
_BARE_TIME_FILLERS = {"", "it", "this", "should be", "will be", "targeting", "aiming for", "expected"}
_EXPLICIT_DATE_OR_WEEKDAY = re.compile(
    r"\b(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2})\b|\b\d{1,2}/\d{1,2}\b",
    re.I,
)
_RESET_TIME_TOKEN = re.compile(
    r"(?:\b(by|at|around|before)\s+)?"
    r"(?:(today|tomorrow)\s+)?"
    r"(?:(by|at|around|before)\s+)?"
    r"(\d{1,2})(?::([0-5]\d))?\s*(am|pm)?\s*"
    r"(PST|PDT|PT|Pacific(?:\s+Time)?|EST|EDT|ET|Eastern(?:\s+Time)?|UTC|GMT)\b"
    r"(?:\s+(today|tomorrow)\b)?",
    re.I,
)


def _resolve_reset_tz(zone: str) -> tzinfo | None:
    normalized = " ".join(zone.upper().split())
    fixed = {
        "PST": -8,
        "PDT": -7,
        "EST": -5,
        "EDT": -4,
        "UTC": 0,
        "GMT": 0,
    }
    if normalized in fixed:
        return timezone(timedelta(hours=fixed[normalized]))
    if normalized in {"PT", "PACIFIC", "PACIFIC TIME"}:
        return ZoneInfo("America/Los_Angeles")
    if normalized in {"ET", "EASTERN", "EASTERN TIME"}:
        return ZoneInfo("America/New_York")
    return None


def _format_reset_match(
    posted: datetime,
    match: re.Match[str],
    context_prefix: str,
    fallback_context: str = "",
) -> str:
    rel1, day1, rel2, hour, minute, period, zone, day2 = match.groups()
    h = int(hour)
    if period:
        if not 1 <= h <= 12:
            return ""
        h = h % 12 + 12 * (period.lower() == "pm")
    elif not minute or h > 23:
        return ""
    src_tz = _resolve_reset_tz(zone)
    if src_tz is None:
        return ""
    day_words = set(re.findall(r"\b(?:today|tomorrow)\b", context_prefix.lower()))
    if day1:
        day_words.add(day1.lower())
    if day2:
        day_words.add(day2.lower())
    if len(day_words) > 1:
        return ""
    if not day_words:
        if _EXPLICIT_DATE_OR_WEEKDAY.search(context_prefix):
            return ""
        if fallback_context:
            fallback_days = set(re.findall(r"\b(?:today|tomorrow)\b", fallback_context.lower()))
            if len(fallback_days) > 1:
                return ""
            if fallback_days:
                day_words = fallback_days
            elif _EXPLICIT_DATE_OR_WEEKDAY.search(fallback_context):
                return ""
    date = posted.astimezone(src_tz).date()
    if "tomorrow" in day_words:
        date += timedelta(days=1)
    local = datetime(date.year, date.month, date.day, h, int(minute or 0), tzinfo=src_tz)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return ""
    if local.astimezone(timezone.utc).astimezone(src_tz).replace(tzinfo=None) != local.replace(tzinfo=None):
        return ""
    sgt = local.astimezone(ZoneInfo("Asia/Singapore"))
    relation = (rel1 or rel2 or "").lower()
    qualifier = {"by": "最迟 ", "before": "早于 ", "around": "约 "}.get(relation, "")
    return f"新加坡时间：{qualifier}{sgt:%m/%d %H:%M} 重置"


def _is_reset_continuation_sentence(sentence: str, match: re.Match[str]) -> bool:
    if _NON_RESET_EVENT_CUE.search(sentence):
        return False
    if _RESET_CONTINUATION_CUE.search(sentence):
        return True
    remainder = re.sub(
        r"[^a-z0-9]+",
        " ",
        (sentence[:match.start()] + " " + sentence[match.end():]).lower(),
    ).strip()
    return remainder in _BARE_TIME_FILLERS


def _reset_note(post: dict[str, Any]) -> str:
    """只按原帖发布日在源时区的日期换算明确的重置时刻，不用采集日期。"""
    text = str(post.get("text") or "")
    if not text:
        return ""
    stamp = post.get("posted_at") or _post_timestamp(post_id(post.get("url")) or "")
    try:
        posted = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if posted.tzinfo is None:
        return ""

    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]

    # 第一阶段：优先同句匹配（reset 与唯一明确时刻在同一句内）
    for sentence in sentences:
        kw = _RESET_KEYWORD.search(sentence)
        if not kw:
            continue
        tail = sentence[kw.end():]
        matches = list(_RESET_TIME_TOKEN.finditer(tail))
        if len(matches) != 1:
            continue
        if note := _format_reset_match(posted, matches[0], tail[:matches[0].end()]):
            return note

    # 第二阶段：受控跨句回退（reset 在前，邻近后续句唯一给出落地时刻，可向前一句继承 today/tomorrow）
    reset_indices = [idx for idx, sentence in enumerate(sentences) if _RESET_KEYWORD.search(sentence)]
    if not reset_indices:
        return ""
    last_reset_idx = reset_indices[-1]
    subsequent_matches: list[tuple[int, str, re.Match[str]]] = []
    for idx in range(last_reset_idx + 1, len(sentences)):
        sentence = sentences[idx]
        for match in _RESET_TIME_TOKEN.finditer(sentence):
            subsequent_matches.append((idx, sentence, match))
    if len(subsequent_matches) != 1:
        return ""
    idx, sentence, match = subsequent_matches[0]
    if idx - last_reset_idx > 2:
        return ""
    if not _is_reset_continuation_sentence(sentence, match):
        return ""
    fallback_context = sentences[idx - 1] if idx - 1 >= last_reset_idx else ""
    return _format_reset_match(posted, match, sentence[:match.end()], fallback_context=fallback_context)


def _watch_note(post: dict[str, Any]) -> str:
    note = _reset_note(post)
    if not note and (quoted := post.get("quoted_post")):
        if quoted_note := _reset_note(quoted):
            return f"引用帖 · {quoted_note}"
    return note


async def _read_posts(page: Any) -> list[dict[str, Any]]:
    script = _POST_JS.replace("POST_SELECTOR", json.dumps(POST_SELECTOR)).replace("LIMIT", str(X_POST_LIMIT))
    items = await page.locator(POST_SELECTOR).evaluate_all(script)
    posts: list[dict[str, Any]] = []
    for item in items:
        href = str(item.get("url") or "")
        pid = post_id(href)
        if not pid:
            continue
        text = (item.get("text") or "").strip()
        content_status = "text" if text else ("media_only" if item.get("has_media") else "unreadable")
        post = {
            "id": pid,
            "url": f"https://x.com{href}" if href.startswith("/") else href,
            "posted_at": item.get("posted_at") or _post_timestamp(pid),
            "author": item.get("author") or "",
            "text": text,
            "content_status": content_status,
        }
        if quoted := item.get("quoted_post"):
            post["quoted_post"] = quoted
        posts.append(post)
    return posts


async def _parse_posts(
    page: Any,
    text: str,
    known_translations: dict[str, str] | None = None,
    *,
    account: str = "",
) -> tuple[dict[str, Any], float, str]:
    """X 观察位的解析。拿不到帖子就是页面结构变了或登录态掉了，绝不当成「没有新消息」。"""
    resolved_account = (account or X_ACCOUNT).strip().lstrip("@")
    lowered = text.lower()
    # ⚠️ 不能只靠 QUOTA_PAGE_SETTLE_SECONDS（默认 5 秒）就读。2026-09-08 生产实测 capture
    # id=249：页面文字里资料头、关注数、Posts/Replies 标签都在（登录态正常），只是时间线
    # 还没渲染，于是 0 条帖子被判成 schema_changed——看板显示「未读到帖子」、日报挂「采集
    # 异常」，全是假警报。等第一条 article 出现再读，等不到才按空结果判。
    try:
        await page.locator(f"{POST_SELECTOR}:has(a[href*='/status/'])").first.wait_for(timeout=X_POST_WAIT_MS)
    except Exception:  # noqa: BLE001 - 等不到就走下面的空结果分支，由那里区分登录态与结构变化
        LOG.warning("timeline did not render within %dms", X_POST_WAIT_MS)
    posts = await _read_posts(page)
    if not posts:
        if any(x in lowered for x in (
            "security verification", "verify you are not a bot", "cloudflare", "turnstile",
            "just a moment", "challenge-running", "attention required", "access denied", "robot or human",
        )):
            return {}, 0.0, "blocked"
        if "sign in" in lowered or "log in" in lowered or "登录" in lowered:
            return {}, 0.0, "auth_required"
        return {}, 0.0, "schema_changed"
    async def _attach_meta(item: dict[str, Any]) -> None:
        item["is_reset"] = is_reset_post(item["text"], X_KEYWORDS)
        txt = (item.get("text") or "").strip()
        if not txt:
            item["text_zh"] = None
            return
        if known_translations and txt in known_translations and known_translations[txt]:
            item["text_zh"] = known_translations[txt]
            set_cached(txt, known_translations[txt])
        else:
            item["text_zh"] = await translate_text(txt)

    await asyncio.gather(*[_attach_meta(p) for p in posts])
    if any(not post.get("text") and post.get("content_status") != "media_only" for post in posts):
        return {"account": resolved_account, "posts": posts}, 0.5, "partial"
    return {"account": resolved_account, "posts": posts}, 0.9, "healthy"


PROVIDER_LABELS = {
    "codex": {"name": "Codex", "icon": "֎", "color": "blue", "tag_color": "blue"},
    "claude": {"name": "Claude", "icon": "✴️", "color": "orange", "tag_color": "orange"},
    "gemini": {"name": "Gemini", "icon": "✦", "color": "purple", "tag_color": "purple"},
    "agy": {"name": "Antigravity", "icon": "∩", "color": "green", "tag_color": "green"},
}
SERIES_COLORS = {
    "codex": "#77b5ff",
    "agy": "#42d39b",
    "agy_third_party": "#fb923c",
    "gemini": "#c084fc",
    "claude": "#f4bd61",
}
STATUS_LABELS = {
    "healthy": "正常", "stale": "数据过期", "auth_required": "需重新登录",
    "blocked": "访问受限", "schema_changed": "页面结构变化", "network_error": "网络错误",
}


def _control_state_path() -> Path:
    return DATA_DIR / "control_state.json"


def get_all_targets() -> list[dict[str, Any]]:
    """获取所有已配置的目标列表（含已停用目标）。"""
    all_targets, _, _, _ = resolve_runtime_topology(data_dir=DATA_DIR, profile_dir=str(PROFILE_DIR))
    return all_targets


def get_active_targets() -> list[dict[str, Any]]:
    """获取当前所有活跃的采集目标列表（仅包含目标与所属浏览器均已启用的目标）。"""
    _, active_targets, _, _ = resolve_runtime_topology(data_dir=DATA_DIR, profile_dir=str(PROFILE_DIR))
    return active_targets


def get_browser_instances() -> list[dict[str, Any]]:
    """获取当前所有已配置的浏览器实例拓扑。"""
    _, _, instances, _ = resolve_runtime_topology(data_dir=DATA_DIR, profile_dir=str(PROFILE_DIR))
    return instances


def get_target_by_id(provider_id: str) -> dict[str, Any] | None:
    for t in get_all_targets():
        if t["id"] == provider_id:
            return t
    return None


def _x_handle(provider: str, fields: dict[str, Any] | None = None) -> str:
    """提取 X 观察位对应的纯 handle（不含 @）。"""
    if fields and fields.get("account"):
        return str(fields["account"]).strip().lstrip("@")
    target = get_target_by_id(provider)
    if target and target.get("account"):
        return str(target["account"]).strip().lstrip("@")
    if str(provider).lower().startswith("x-"):
        return str(provider)[2:].strip().lstrip("@")
    return X_ACCOUNT


def _provider_label(provider: str) -> dict[str, str]:
    target = get_target_by_id(provider)
    if target:
        return {
            "name": target["name"],
            "icon": target["icon"],
            "color": target["color"],
            "tag_color": target["tag_color"],
        }
    kind = provider_kind(provider)
    base = PROVIDER_LABELS.get(kind, {"name": provider, "icon": "•", "color": "grey", "tag_color": "grey"})
    name = base["name"] if provider == kind else f"{base['name']} ({provider})"
    return {
        "name": name,
        "icon": base["icon"],
        "color": base.get("color", "grey"),
        "tag_color": base.get("tag_color", "blue"),
    }



def _display_tz() -> tzinfo:
    try:
        return ZoneInfo(DISPLAY_TZ)
    except Exception:  # noqa: BLE001 - 时区库缺失不该让日报发不出去
        return timezone.utc


def _with_absolute_resets(fields: dict[str, Any]) -> dict[str, Any]:
    """把重置与到期文案换算成绝对时间存下来，下游不再各自猜时区。"""
    now = datetime.now().astimezone()
    for source, target in (
        ("reset_at", "reset_at_iso"),
        ("weekly_reset_at", "weekly_reset_at_iso"),
        ("monthly_reset_at", "monthly_reset_at_iso"),
        ("third_party_reset_at", "third_party_reset_at_iso"),
        ("third_party_weekly_reset_at", "third_party_weekly_reset_at_iso"),
        ("resets_expires_at", "resets_expires_at_iso"),
    ):
        moment = normalize_reset(fields.get(source), now)
        if moment is not None:
            fields[target] = moment.isoformat()
    return fields


def _reset_phrase(fields: dict[str, Any], key: str) -> str:
    """渲染成「重置 16:40 · 3h 47min」；认不出来就原样回显，不猜。

    移动端卡片一格只有半屏宽，文案每长一个字就更容易折行：同一天省掉日期，倒计时用
    英文单位，且**不带「后」**——这一行的语境已经是重置倒计时，那个字纯占宽度。
    """
    raw = str(fields.get(key) or "").strip()
    iso = fields.get(f"{key}_iso")
    if not iso:
        return raw
    try:
        moment = datetime.fromisoformat(str(iso)).astimezone(_display_tz())
    except ValueError:
        return raw
    now = datetime.now(tz=_display_tz())
    stamp = f"{moment:%H:%M}" if moment.date() == now.date() else f"{moment:%-m/%-d %H:%M}"
    minutes = int((moment - now).total_seconds() // 60)
    if minutes <= 0:
        return f"{stamp} · 已过"
    return f"{stamp} · {countdown_label(minutes)}"


def _quota_color(left: float | None) -> str:
    return "red" if left is not None and left <= 0 else "green"


def _metric_cell(name: str, remaining: Any, note: str, color: str = "") -> dict[str, str]:
    """一格：指标名、数值，副信息走 ``note``。

    副信息**必须**放 note 不能拼进 value——飞书 markdown 不支持行内字号，同一个 markdown
    元素里的字只能一样大；中枢把 note 单独渲染成 notation 号，窄屏下正好省出那点宽度，
    「重置 9/14 10:33 · 6d 21h」才不折行。
    """
    if remaining is None:
        return {"name": name, "value": "暂无数据"}
    head = f"<font color='{color}'>**{remaining}**</font>" if color else f"**{remaining}**"
    cell = {"name": name, "value": head}
    if note:
        cell["note"] = f"<font color='grey'>{note}</font>"
    return cell


def build_quota_card(item: dict[str, Any]) -> dict[str, Any]:
    """构建通用的卡片展示模型（Card ViewModel），供飞书卡片与网页端通用。

    展示逻辑全在此处收敛：
    1. 标题与图标（🟢 Codex / 🟣 Claude / 🐦 @thsottiaux）；
    2. 5h 与周限额指标（数值、红/绿状态色、单行紧凑倒计时与副状态）；
    3. 附加信息条（状态异常高亮、💡 重置额度及到期时间、Credits）；
    4. 采集元信息与截图。
    """
    provider = item.get("provider", "")
    kind = provider_kind(provider)
    label = _provider_label(provider)
    fields = item.get("fields") or {}
    status = item.get("status", "stale")
    captured_at = item.get("captured_at")

    captured_fmt = ""
    if captured_at:
        try:
            moment = datetime.fromisoformat(str(captured_at)).astimezone(_display_tz())
            captured_fmt = moment.strftime("%Y/%m/%d %H:%M")
        except Exception:
            captured_fmt = str(captured_at)

    screenshot_url = item.get("screenshot_url")

    # X 观察位卡片模型
    if kind == "x" or provider == X_PROVIDER:
        account = _x_handle(provider, fields)
        raw_name = str(label.get("name") or "")
        if raw_name and account and raw_name.lower() != f"@{account.lower()}":
            title = raw_name if f"@{account.lower()}" in raw_name.lower() else f"{raw_name} (@{account})"
        else:
            title = f"@{account}" if account else raw_name
        raw_posts = fields.get("posts") or []
        posts = []
        for p in raw_posts:
            p_copy = dict(p)
            if not p_copy.get("text_zh") and p_copy.get("text"):
                cached_zh = get_cached(p_copy["text"])
                if cached_zh:
                    p_copy["text_zh"] = cached_zh
            if note := _watch_note(p):
                p_copy["text_zh"] = f"{p_copy.get('text_zh') or ''} 【{note}】".strip()
            posts.append(p_copy)
        return {
            "provider": provider,
            "kind": "watch",
            "icon": "🐦",
            "title": title,
            "status": status,
            "status_label": "部分帖子正文未提取" if status == "partial" else STATUS_LABELS.get(status, status),
            "status_color": "ok" if status == "healthy" else "warn",
            "account": account,
            "posts": posts,
            "meta": f"采集：{captured_fmt} · 重置预告观察位" if captured_fmt else "重置预告观察位",
            "screenshot_url": screenshot_url,
        }

    # 常规额度卡片模型
    weekly_remaining = fields.get("weekly_remaining")
    weekly_left = percent(weekly_remaining)
    five_remaining = fields.get("remaining")
    five_left = percent(five_remaining)

    if fields.get("session_state") == "idle":
        five_note = "会话未开始"
    elif fields.get("reset_at"):
        five_note = f"重置 {_reset_phrase(fields, 'reset_at')}"
    elif weekly_left is not None and weekly_left <= 0:
        five_note = "等待周额度重置"
    elif five_left is not None and five_left >= 100:
        five_note = ""
    else:
        five_note = ""

    weekly_reset = _reset_phrase(fields, "weekly_reset_at")

    has_monthly_only = fields.get("monthly_remaining") is not None and fields.get("remaining") is None and weekly_remaining is None
    short_window_label = "当前用量" if kind == "gemini" else ("Gemini 5h" if kind == "agy" else "5h")
    weekly_window_label = "Gemini 周" if kind == "agy" else "周额度"
    metrics = [] if has_monthly_only else [
        {
            "key": "5h",
            "label": short_window_label,
            "value": five_remaining if five_remaining is not None else "暂无数据",
            "color": _quota_color(five_left),
            "note": five_note,
            "reset_at_iso": fields.get("reset_at_iso"),
            "reset_at": fields.get("reset_at"),
        },
        {
            "key": "weekly",
            "label": weekly_window_label,
            "value": weekly_remaining if weekly_remaining is not None else "暂无数据",
            "color": _quota_color(weekly_left),
            "note": f"重置 {weekly_reset}" if weekly_reset else "",
            "reset_at_iso": fields.get("weekly_reset_at_iso"),
            "reset_at": fields.get("weekly_reset_at"),
        },
    ]
    sub_sections: list[dict[str, Any]] = []
    if kind == "agy":
        tp_five = fields.get("third_party_remaining")
        tp_five_left = percent(tp_five)
        tp_five_reset = _reset_phrase(fields, "third_party_reset_at")
        tp_week = fields.get("third_party_weekly_remaining")
        tp_week_left = percent(tp_week)
        tp_week_reset = _reset_phrase(fields, "third_party_weekly_reset_at")
        tp_metrics = [
            {
                "key": "third_party_5h",
                "label": "Claude/GPT 5h",
                "value": tp_five if tp_five is not None else "暂无数据",
                "color": _quota_color(tp_five_left),
                "note": f"重置 {tp_five_reset}" if tp_five_reset else "",
                "reset_at_iso": fields.get("third_party_reset_at_iso"),
                "reset_at": fields.get("third_party_reset_at"),
            },
            {
                "key": "third_party_weekly",
                "label": "Claude/GPT 周",
                "value": tp_week if tp_week is not None else "暂无数据",
                "color": _quota_color(tp_week_left),
                "note": f"重置 {tp_week_reset}" if tp_week_reset else "",
                "reset_at_iso": fields.get("third_party_weekly_reset_at_iso"),
                "reset_at": fields.get("third_party_weekly_reset_at"),
            },
        ]
        if tp_five is not None or tp_week is not None:
            metrics.extend(tp_metrics)
        sub_sections = [
            {
                "key": "agy_gemini",
                "label": "AGY · Gemini",
                "series_color": SERIES_COLORS["agy"],
                "metrics": [
                    {**metrics[0], "label": "5h"},
                    {**metrics[1], "label": "周额度"},
                ],
            },
            {
                "key": "agy_third_party",
                "label": "AGY · Claude/GPT",
                "series_color": SERIES_COLORS["agy_third_party"],
                "metrics": [
                    {**tp_metrics[0], "label": "5h"},
                    {**tp_metrics[1], "label": "周额度"},
                ],
            },
        ]
    elif fields.get("monthly_remaining") is not None:
        monthly_left = percent(fields.get("monthly_remaining"))
        monthly_reset = _reset_phrase(fields, "monthly_reset_at")
        metrics.append({
            "key": "monthly",
            "label": "月额度",
            "value": fields["monthly_remaining"],
            "color": _quota_color(monthly_left),
            "note": f"重置 {monthly_reset}" if monthly_reset else "",
            "reset_at_iso": fields.get("monthly_reset_at_iso"),
            "reset_at": fields.get("monthly_reset_at"),
        })

    extra_notes: list[dict[str, str]] = []
    if status != "healthy":
        status_text = STATUS_LABELS.get(status, status)
        extra_notes.append({
            "key": "status",
            "text": status_text,
            "color": "red",
            "feishu_text": f"<font color='red'>{status_text}</font>",
            "html": f"<span style='color:var(--warn)'>{status_text}</span>",
        })

    resets_avail = fields.get("resets_available")
    if resets_avail is not None and int(resets_avail or 0) > 0:
        resets_num = int(resets_avail)
        exp_phrase = _reset_phrase(fields, "resets_expires_at")
        exp_suffix = f" ({exp_phrase.split(' · ')[0]} 到期)" if exp_phrase else ""
        reset_text = f"💡 重置额度 {resets_num} 次{exp_suffix}"
        extra_notes.append({
            "key": "resets",
            "text": reset_text,
            "color": "green",
            "feishu_text": f"<font color='grey'>💡 重置额度 </font><font color='green'>**{resets_num}**</font><font color='grey'> 次{exp_suffix}</font>",
            "html": f"💡 重置额度 <strong style='color:var(--ok)'>{resets_num}</strong> 次{exp_suffix}",
        })

    if fields.get("credits_remaining") is not None:
        credits_val = fields["credits_remaining"]
        credits_text = f"Credits {credits_val}"
        extra_notes.append({
            "key": "credits",
            "text": credits_text,
            "color": "grey",
            "feishu_text": f"<font color='grey'>{credits_text}</font>",
            "html": f"<span style='color:var(--muted)'>{credits_text}</span>",
        })

    if fields.get("plan"):
        plan_text = f"方案 {fields['plan']}"
        extra_notes.append({
            "key": "plan",
            "text": plan_text,
            "color": "grey",
            "feishu_text": f"<font color='grey'>{plan_text}</font>",
            "html": f"<span style='color:var(--muted)'>{plan_text}</span>",
        })

    conf_str = f"{round(float(item['confidence']) * 100)}%" if item.get("confidence") is not None else "—"
    win_str = fields.get("window") or "—"
    meta_parts = []
    if captured_fmt:
        meta_parts.append(f"采集：{captured_fmt}")
    meta_parts.append(f"窗口：{win_str}")
    meta_parts.append(f"解析置信度：{conf_str}")
    meta_text = " · ".join(meta_parts)

    short_label_map = {
        "codex": "Codex",
        "claude": "Claude",
        "gemini": "Gemini 网页",
        "agy": "Antigravity",
    }
    card_payload: dict[str, Any] = {
        "provider": provider,
        "kind": "quota",
        "service_kind": kind,
        "service_label": short_label_map.get(kind, label.get("name", provider)),
        "series_color": SERIES_COLORS.get(kind, "#77b5ff"),
        "icon": label.get("icon", "•"),
        "title": label.get("name", provider),
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "status_color": "ok" if status == "healthy" else "warn",
        "metrics": metrics,
        "extra_notes": extra_notes,
        "meta": meta_text,
        "screenshot_url": screenshot_url,
        "trend_url": f"{PUBLIC_API_PREFIX}/providers/{provider}/trend.png",
    }
    if sub_sections:
        card_payload["sub_sections"] = sub_sections
    return card_payload


def _provider_segments(item: dict[str, Any]) -> list[dict[str, Any]]:
    """一个平台两段：一行标题 + 一行两格指标（直接消费 build_quota_card 保证与网页完全对齐）。"""
    card = build_quota_card(item)
    label_text = f"**{card['icon']} {card['title']}**"
    metric_cells = []
    for m in card["metrics"]:
        val_color = m.get("color")
        val_str = f"<font color='{val_color}'>**{m['value']}**</font>" if val_color else f"**{m['value']}**"
        cell = {"name": m["label"], "value": val_str}
        if m.get("note"):
            cell["note"] = f"<font color='grey'>{m['note']}</font>"
        metric_cells.append(cell)

    segments: list[dict[str, Any]] = [
        {"kind": "text", "text": label_text},
        {"kind": "fields", "fields": metric_cells},
    ]

    extra_parts = [e.get("feishu_text", e["text"]) for e in card.get("extra_notes", [])]
    if extra_parts:
        segments.append({
            "kind": "fields",
            "fields": [
                {
                    "name": "",
                    "value": "",
                    "note": " <font color='grey'>·</font> ".join(extra_parts),
                }
            ],
        })

    return segments


def _send_notification_request(request: urllib.request.Request) -> tuple[int, str]:
    resp = urllib.request.urlopen(request, timeout=20)
    try:
        raw = resp.read()
        code = getattr(resp, "status", None)
        if code is None and hasattr(resp, "getcode"):
            code = resp.getcode()
        http_status = int(code) if code is not None else 200
        excerpt = raw.decode("utf-8", errors="replace")[:500] if isinstance(raw, (bytes, bytearray)) else str(raw)[:500]
        return http_status, excerpt
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


async def _notify(event: str, title: str, *, summary: str = "", subtitle: str = "",
                  theme: str = "", level: str = "info", tags: list[dict[str, str]] | None = None,
                  segments: list[dict[str, Any]] | None = None,
                  screenshot_paths: list[Path] | None = None, dedup_key: str = "") -> None:
    endpoint = os.getenv("NOTIFY_ENDPOINT", "").strip()
    token = os.getenv("NOTIFY_SOURCE_TOKEN", "").strip()
    actual_dedup_key = dedup_key or f"quota:{event}:{int(time.time())}"
    # ⚠️ summary 和 segments 会被飞书卡片**依次**渲染：同一段文字既传 summary 又传一个
    # text segment，卡片里就会出现两遍（2026-09-07 实测的日报重复就是这么来的）。
    # 明细一律走 segments，summary 只留一句概述或留空。
    body_segments: list[dict[str, Any]] = list(segments or [])
    if not endpoint or not token:
        log_payload: dict[str, Any] = {
            "source": "quota-monitor",
            "event": event,
            "level": level,
            "title": title,
            "subtitle": subtitle,
            "summary": summary,
            "segments": body_segments,
            "images": [{"filename": p.name} for p in (screenshot_paths or [])],
            "link": {"text": "查看额度历史", "url": PUBLIC_LINK},
            "dedup_key": actual_dedup_key,
        }
        if theme:
            log_payload["theme"] = theme
        if tags:
            log_payload["tags"] = tags
        _record_notification(
            event=event,
            level=level,
            dedup_key=actual_dedup_key,
            title=title,
            subtitle=subtitle,
            summary=summary,
            log_payload=log_payload,
            status="skipped",
            error="notify_not_configured",
        )
        return
    images: list[dict[str, str]] = []
    images_meta: list[dict[str, Any]] = []
    for index, path in enumerate(screenshot_paths or []):
        try:
            raw = path.read_bytes()
            if len(raw) > 2 * 1024 * 1024:
                LOG.warning("notification image too large path=%s", path)
                continue
            ref = f"screen-{index}"
            stem = path.stem
            if stem.endswith("-trend"):
                provider_key = stem[:-len("-trend")]
                if provider_key.startswith("group-"):
                    group_label = provider_key[len("group-"):]
                    caption = f"{group_label} 额度综合趋势"
                else:
                    caption = f"{_provider_label(provider_key).get('name', provider_key)} 周限额趋势"
            else:
                base, sep, suffix = stem.rpartition("-")
                provider_key = base if (sep and suffix.isdigit()) else stem.split("-")[0]
                caption = f"{_provider_label(provider_key).get('name', provider_key)} 截图"
            images.append({"ref": ref, "caption": caption, "png_base64": base64.b64encode(raw).decode()})
            images_meta.append({"ref": ref, "caption": caption, "bytes": len(raw)})
            body_segments.append({"kind": "image", "image_ref": ref})
        except OSError:
            continue
    payload = {"source": "quota-monitor", "event": event, "level": level,
               "title": title, "subtitle": subtitle, "summary": summary,
               "segments": body_segments, "images": images,
               "link": {"text": "查看额度历史", "url": PUBLIC_LINK},
               "dedup_key": actual_dedup_key}
    if theme:
        payload["theme"] = theme
    if tags:
        payload["tags"] = tags
    log_payload = {**payload, "images": images_meta}
    body = json.dumps(payload, ensure_ascii=False).encode()
    request = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Notify-Source": "quota-monitor", "X-Notify-Token": token,
    })
    status = "sent"
    http_status: int | None = None
    response_excerpt = ""
    error_text = ""
    try:
        http_status, response_excerpt = await asyncio.to_thread(_send_notification_request, request)
        LOG.info(
            "notification sent event=%s status=%s dedup_key=%s title=%s",
            event, http_status, actual_dedup_key, title,
        )
    except urllib.error.HTTPError as exc:
        status = "failed"
        http_status = int(exc.code)
        try:
            err_raw = exc.read()
            response_excerpt = err_raw.decode("utf-8", errors="replace")[:500]
        except Exception:
            response_excerpt = ""
        error_text = f"HTTPError: {exc.code} {exc.reason}"[:500]
        LOG.warning(
            "notification failed event=%s status=%s dedup_key=%s reason=HTTPError",
            event, http_status, actual_dedup_key,
        )
    except Exception as exc:
        status = "failed"
        error_text = f"{type(exc).__name__}: {exc}"[:500]
        LOG.warning(
            "notification failed event=%s dedup_key=%s reason=%s",
            event, actual_dedup_key, type(exc).__name__,
        )
    _record_notification(
        event=event,
        level=level,
        dedup_key=actual_dedup_key,
        title=title,
        subtitle=subtitle,
        summary=summary,
        log_payload=log_payload,
        status=status,
        http_status=http_status,
        response_excerpt=response_excerpt,
        error=error_text,
    )


async def _force_repaint(page: Any) -> None:
    """截图前强制页面产出一帧新画面。

    ⚠️ Xvfb 下的 Chromium 对**完全静止**的页面会停止产帧，而 ``Page.captureScreenshot``
    要等一帧新画面才返回——2026-09-08 生产实测：codex 分析页 ``document.getAnimations()``
    为 0，空闲后第一次截图必然 30s 超时（连续 8 轮采集全挂）；claude 页有 5 个常驻动画一直
    产帧，因此从没失败过。先做一次可见变化（切前台 + 指针移动 + 1px 滚动回滚），同一张图
    随即 0.1s 返回。这不是重试能解决的问题，重试前必须先制造这一帧。
    """
    await page.bring_to_front()
    await page.mouse.move(20, 20)
    await page.evaluate("() => { window.scrollBy(0, 1); window.scrollBy(0, -1); }")
    await page.wait_for_timeout(400)


def _x_screenshot_height(viewport_height: float, article_bottom: float) -> int:
    """Return a bounded document height ending shortly after the last loaded post."""
    height = max(viewport_height, article_bottom + X_SCREENSHOT_PADDING_PX)
    return min(int(height), X_SCREENSHOT_MAX_HEIGHT_PX)


async def _x_screenshot_clip(page: Any) -> dict[str, int] | None:
    """Build a compact clip from the X timeline's rendered article boundary."""
    try:
        metrics = await page.evaluate(
            """() => {
                const articles = Array.from(document.querySelectorAll(POST_SELECTOR));
                const bottoms = articles.map((article) => {
                    const rect = article.getBoundingClientRect();
                    return rect.bottom + window.scrollY;
                }).filter(Number.isFinite);
                return {
                    viewport_width: window.innerWidth,
                    viewport_height: window.innerHeight,
                    article_bottom: bottoms.length ? Math.max(...bottoms) : 0,
                };
            }""".replace("POST_SELECTOR", json.dumps(POST_SELECTOR))
        )
        if not isinstance(metrics, dict):
            return None
        width = float(metrics.get("viewport_width", 0))
        viewport_height = float(metrics.get("viewport_height", 0))
        article_bottom = float(metrics.get("article_bottom", 0))
        if width <= 0 or viewport_height <= 0 or article_bottom <= 0:
            return None
        return {
            "x": 0,
            "y": 0,
            "width": int(width),
            "height": _x_screenshot_height(viewport_height, article_bottom),
        }
    except Exception as exc:  # noqa: BLE001 - screenshot can safely fall back to the viewport
        LOG.warning("failed to calculate X screenshot clip: %s: %s", type(exc).__name__, exc)
        return None


async def _x_screenshot_via_cdp(page: Any, path: Path, clip: dict[str, int]) -> None:
    """Capture a DOM-bounded X screenshot with the virtual list inside the viewport."""
    session = await page.context.new_cdp_session(page)
    emulation_set = False
    try:
        await session.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": clip["width"], "height": clip["height"], "deviceScaleFactor": 1, "mobile": False},
        )
        emulation_set = True
        await _force_repaint(page)
        result = await asyncio.wait_for(
            session.send(
                "Page.captureScreenshot",
                {
                    "format": "png",
                    "fromSurface": True,
                    "captureBeyondViewport": False,
                    "clip": {**clip, "scale": 1},
                },
            ),
            timeout=SCREENSHOT_TIMEOUT_MS / 1000,
        )
        encoded = result.get("data") if isinstance(result, dict) else None
        if not isinstance(encoded, str) or not encoded:
            raise RuntimeError("Page.captureScreenshot returned no PNG data")
        path.write_bytes(base64.b64decode(encoded, validate=True))
    finally:
        if emulation_set:
            try:
                await session.send("Emulation.clearDeviceMetricsOverride", {})
            except Exception as exc:  # noqa: BLE001 - cleanup must not hide the capture error
                LOG.warning("failed to clear X screenshot viewport override: %s: %s", type(exc).__name__, exc)
        try:
            await session.detach()
        except Exception as exc:  # noqa: BLE001 - the CDP session is disposable
            LOG.warning("failed to detach X screenshot CDP session: %s: %s", type(exc).__name__, exc)


async def _screenshot(page: Any, provider: str) -> tuple[Path | None, str]:
    """取证截图。失败时返回 ``(None, 错误)``，**不产出指向不存在文件的路径**。

    ⚠️ 该写法自 2026-09-08 起改正：截图原本与读文字共用一个 ``try``，超时就把整条采集的
    ``status`` 写成 ``network_error``。文字其实解析成功（confidence 1.0），后果有三层：
    看板显示「网络错误」、日报常挂「采集异常」、而 ``weekly_reset_candidate`` 要求前后两次
    都 healthy，于是 **codex 的周额度重置告警被静默停用**。截图缺一张只是证据少一张。
    另外失败时旧代码仍把路径写进库，看板的 ``<img>`` 因此 404，页面上是一排碎图。
    """
    error = ""
    is_x = provider_kind(provider) == "x" or provider == X_PROVIDER
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)  # 首轮采集时 _db() 还没建过目录
    for attempt in range(2):
        path = SCREENSHOT_DIR / f"{provider}-{int(time.time())}.png"
        try:
            await _force_repaint(page)
            if is_x:
                clip = await _x_screenshot_clip(page)
                if clip is not None:
                    try:
                        await _x_screenshot_via_cdp(page, path, clip)
                        return path, ""
                    except Exception as exc:
                        LOG.warning("X timeline screenshot failed, trying viewport: %s", exc)
            await page.screenshot(path=str(path), full_page=not is_x, timeout=SCREENSHOT_TIMEOUT_MS)
            return path, ""
        except Exception as exc:  # noqa: BLE001 - 截图失败不影响本轮采集结果
            error = f"screenshot: {type(exc).__name__}: {str(exc)[:200]}"
            LOG.warning("screenshot failed provider=%s attempt=%d reason=%s", provider, attempt + 1, error)
    return None, error


async def _notify_post(item: dict[str, Any], screenshot_path: Path | None) -> None:
    """观察位的推送：一条帖子一张卡。

    正文按 300 字截断——飞书卡片一格半屏宽，长推文会把卡片撑成一屏；要看全文点原帖。
    """
    stamp = ""
    try:
        stamp = f"{datetime.fromisoformat(str(item['posted_at']).replace('Z', '+00:00')).astimezone(_display_tz()):%m/%d %H:%M}"
    except ValueError:
        stamp = str(item.get("posted_at") or "")
    body = item["text"].strip().replace("\n", " ")
    if len(body) > 300:
        body = body[:300] + "…"
    handle = str(item.get("watch_account") or item.get("author") or X_ACCOUNT).strip().lstrip("@")
    segments = [
        {"kind": "text", "text": f"**📣 @{str(item.get('author') or handle).lstrip('@')}**　<font color='grey'>{stamp}</font>"},
        {"kind": "text", "text": body},
    ]
    zh_body = (item.get("text_zh") or "").strip().replace("\n", " ")
    if zh_body:
        if len(zh_body) > 300:
            zh_body = zh_body[:300] + "…"
        segments.append({"kind": "text", "text": f"<font color='grey'>翻译：{zh_body}</font>"})
    if note := _watch_note(item):
        segments.append({"kind": "text", "text": note})
    segments.append({"kind": "text", "text": f"<font color='grey'>{item['url']}</font>"})

    await _notify(
        "quota.x_post",
        f"@{handle} 发布重置相关动态",
        subtitle=f"发布于 {stamp} · {TZ_LABEL}",
        level="warn",
        tags=[{"text": "重置预告", "color": "orange"}],
        segments=segments,
        screenshot_paths=[screenshot_path] if screenshot_path else [],
        dedup_key=f"quota:x_post:{handle}:{item['id']}",
    )


async def _capture(page: Any, provider: str) -> dict[str, Any]:
    captured_at = _utc_now()
    error = ""
    status = "healthy"
    confidence = 0.0
    text = ""
    fields: dict[str, Any] = {}
    screenshot_path: Path | None = None
    try:
        await page.reload(wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(int(PAGE_SETTLE_SECONDS * 1000))
        text = await page.locator("body").inner_text(timeout=15_000)
        if provider_kind(provider) == "x" or provider == X_PROVIDER:
            known_translations: dict[str, str] = {}
            try:
                conn_prev = _db()
                prev_row = conn_prev.execute(
                    "SELECT fields_json FROM captures WHERE provider=? AND status IN ('healthy','partial') ORDER BY id DESC LIMIT 1",
                    (provider,),
                ).fetchone()
                conn_prev.close()
                if prev_row and prev_row["fields_json"]:
                    prev_fields = json.loads(prev_row["fields_json"] or "{}")
                    for p in prev_fields.get("posts", []):
                        p_txt = (p.get("text") or "").strip()
                        p_zh = (p.get("text_zh") or "").strip()
                        if p_txt and p_zh:
                            known_translations[p_txt] = p_zh
            except Exception as e:
                LOG.debug("failed to load known translations for %s: %s", provider, e)
            fields, confidence, status = await _parse_posts(
                page, text, known_translations=known_translations, account=_x_handle(provider)
            )
        else:
            fields, confidence, status = _parse(provider, text)

        # SPA 异步数据加载与骨架屏轮询等待：
        # 若页面显示正在加载（如 Codex 的 "Loading usage settings…"），以短间隔轮询等待渲染完成（最多等待 ~15 秒）；
        # 若仍超时，触发一次单次页面 reload 补救重试（类似人工刷新），避免首屏卡死被直接落库为 loading。
        if status == "loading" and provider_kind(provider) != "x":
            for _ in range(10):
                await page.wait_for_timeout(1500)
                try:
                    text = await page.locator("body").inner_text(timeout=15_000)
                    fields, confidence, status = _parse(provider, text)
                except Exception:
                    continue
                if status != "loading":
                    break

            if status == "loading":
                LOG.info("provider %s still loading after settle wait, retrying single reload", provider)
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60_000)
                    await page.wait_for_timeout(int(PAGE_SETTLE_SECONDS * 1000))
                    for _ in range(10):
                        try:
                            text = await page.locator("body").inner_text(timeout=15_000)
                            fields, confidence, status = _parse(provider, text)
                        except Exception:
                            continue
                        if status != "loading":
                            break
                        await page.wait_for_timeout(1500)
                except Exception as reload_err:
                    LOG.debug("reload retry for %s failed: %s", provider, reload_err)

        if provider_kind(provider) == "claude" and status != "blocked":
            meters = await page.locator("[role=meter][aria-valuenow][aria-valuemax='100']").evaluate_all(
                "els => els.map(e => ({value:e.getAttribute('aria-valuenow'), text:e.getAttribute('aria-valuetext') || ''}))"
            )
            numeric_meters = [item for item in meters if re.fullmatch(r"\d+(?:\.\d+)?", str(item.get("value", "")))]
            if numeric_meters:
                session_used = float(numeric_meters[0]["value"])
                fields["session_used_percent"] = numeric_meters[0]["value"]
                fields["used"] = f"{session_used:g}%"
                fields["remaining"] = f"{100.0 - session_used:g}%"
                fields["unit"] = "%"
                fields["window"] = "5-hour session"
                if len(numeric_meters) > 1:
                    weekly_used = float(numeric_meters[1]["value"])
                    fields["weekly_used_percent"] = f"{weekly_used:g}%"
                    fields["weekly_remaining"] = f"{100.0 - weekly_used:g}%"
                confidence = max(confidence, 0.9)
                status = "healthy"
        if provider_kind(provider) == "agy" and status == "healthy":
            # 将右侧 Usage 弹窗滚动到 Gemini Models 靠顶位置，尽量使 Gemini Models 与 Claude & GPT models 同屏入镜
            try:
                await page.evaluate(
                    """() => {
                        const candidates = [...document.querySelectorAll('div,section,main')];
                        for (const el of candidates) {
                            if (el.scrollHeight > el.clientHeight + 40 && (el.innerText || '').includes('Gemini Models')) {
                                el.scrollTop = Math.min(el.scrollHeight - el.clientHeight, 175);
                                break;
                            }
                        }
                    }"""
                )
                await page.wait_for_timeout(200)
            except Exception:
                pass
    except Exception as exc:  # 保留失败记录，不能静默丢失截图/错误
        error = type(exc).__name__ + ": " + str(exc)[:500]
        status = "network_error"
    screenshot_path, screenshot_error = await _screenshot(page, provider)
    if screenshot_error:
        error = f"{error} | {screenshot_error}" if error else screenshot_error
    fields = _with_absolute_resets(fields)
    digest = ""
    if screenshot_path and screenshot_path.exists():
        digest = hashlib.sha256(screenshot_path.read_bytes()).hexdigest()
    conn = _db()
    previous = conn.execute(
        "SELECT fields_json, status FROM captures WHERE provider=? AND status='healthy' ORDER BY id DESC LIMIT 1", (provider,)
    ).fetchone()
    reset_key = f"{provider}:{fields.get('reset_at','')}" if fields.get("reset_at") else None
    reset_detected = False
    third_party_reset_detected = False
    limit_reset_detected = False
    old_fields: dict[str, Any] = {}
    if provider_kind(provider) != "x" and provider != X_PROVIDER and previous and status == "healthy" and previous["status"] == "healthy":
        try:
            old_fields = json.loads(previous["fields_json"] or "{}")
        except json.JSONDecodeError:
            old_fields = {}
        reset_detected = weekly_reset_candidate(
            {"status": status, "fields": fields},
            {"status": previous["status"], "fields": old_fields},
        )
        third_party_reset_detected = third_party_weekly_reset_candidate(
            {"status": status, "fields": fields},
            {"status": previous["status"], "fields": old_fields},
        )
        limit_reset_detected = limit_reset_candidate(
            {"status": status, "fields": fields},
            {"status": previous["status"], "fields": old_fields},
        )
    conn.execute(
        "INSERT INTO captures(provider,captured_at,url,text,fields_json,status,confidence,screenshot_path,screenshot_sha256,error,reset_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (provider, captured_at, str(getattr(page, "url", "")), text, json.dumps(fields, ensure_ascii=False), status,
         confidence, str(screenshot_path) if screenshot_path else None, digest, error, reset_key),
    )
    conn.commit()
    pruned = _prune_expired(conn)
    if reset_detected:
        reset_detected = record_event_once(
            conn, event_key(provider, {"weekly_reset_at": fields.get("weekly_reset_at"), "weekly_remaining": fields.get("weekly_remaining")}), provider, captured_at,
            {"provider": provider, "fields": fields, "screenshot_sha256": digest},
        )
    if third_party_reset_detected:
        third_party_reset_detected = record_event_once(
            conn,
            f"{provider}:third_party_weekly:{fields.get('third_party_weekly_reset_at') or fields.get('third_party_weekly_remaining') or 'unknown'}",
            provider,
            captured_at,
            {"provider": provider, "fields": fields, "screenshot_sha256": digest},
        )
    if limit_reset_detected:
        limit_reset_detected = record_event_once(
            conn, f"limit_reset:{provider}:{fields.get('resets_available')}:{fields.get('resets_expires_at', '')}", provider, captured_at,
            {"provider": provider, "fields": fields, "screenshot_sha256": digest},
        )
    # 观察位的告警按帖子去重：键用 status id，和额度那条重置事件走同一张表，
    # 因此过了保留期被清掉采集明细也不会重复推送。
    new_posts: list[dict[str, Any]] = []
    watch_handle = _x_handle(provider, fields)
    if (provider_kind(provider) == "x" or provider == X_PROVIDER) and status in ("healthy", "partial"):
        for item in alertable_posts(fields.get("posts", []), datetime.now(timezone.utc),
                                    keywords=X_KEYWORDS, max_age_hours=X_MAX_AGE_HOURS):
            if record_event_once(conn, f"x:{watch_handle}:{item['id']}", provider, captured_at, item):
                new_posts.append(item)
    conn.close()
    LOG.info("capture provider=%s status=%s confidence=%.2f screenshot=%s pruned=%d", provider, status, confidence, bool(digest), pruned)
    result = {"provider": provider, "status": status, "fields": fields, "screenshot_path": screenshot_path,
              "captured_at": captured_at, "reset_detected": reset_detected,
              "limit_reset_detected": limit_reset_detected, "new_posts": new_posts}
    for item in new_posts:
        notify_item = {**item, "watch_account": watch_handle} if watch_handle else item
        await _notify_post(notify_item, screenshot_path)
    if reset_detected:
        label = _provider_label(provider)
        # 与日报同样的理由：值会折行，不能用靠行数对齐的 section 三列。
        cells: list[dict[str, str]] = [{
            "name": "剩余",
            "value": f"<font color='green'>**{fields.get('weekly_remaining', '未知')}**</font>",
        }]
        if old_fields.get("weekly_remaining"):
            cells[0]["note"] = f"<font color='grey'>重置前 {old_fields['weekly_remaining']}</font>"
        next_reset = _reset_phrase(fields, "weekly_reset_at")
        if next_reset:
            cells.append({"name": "下次重置", "value": f"**{next_reset}**"})
        moment = datetime.fromisoformat(captured_at).astimezone(_display_tz())
        reset_paths: list[Path] = []
        if screenshot_path and Path(screenshot_path).is_file():
            reset_paths.append(Path(screenshot_path))
        try:
            conn_trend = _db()
            trend_bytes = generate_weekly_trend_chart(
                provider=provider,
                conn=conn_trend,
                title_label=label.get("name", provider),
                days=RETENTION_DAYS,
                tz=_display_tz(),
            )
            conn_trend.close()
            trend_path = SCREENSHOT_DIR / f"{provider}-trend.png"
            trend_path.write_bytes(trend_bytes)
            reset_paths.append(trend_path)
        except Exception as exc:
            LOG.warning("failed to generate trend chart on reset provider=%s: %s", provider, exc)
        await _notify(
            "quota.reset",
            f"{label['name']} 周额度已重置",
            subtitle=f"检测于 {moment:%Y/%m/%d %H:%M} · {TZ_LABEL}",
            level="warn",
            tags=[{"text": "周额度", "color": label.get("tag_color", "blue")}],
            segments=[
                {"kind": "text", "text": f"**♻️ {label['name']} 周额度**"},
                {"kind": "fields", "fields": cells},
            ],
            screenshot_paths=reset_paths,
            dedup_key=f"quota:weekly_reset:{provider}:{fields.get('weekly_reset_at','')}",
        )
    if third_party_reset_detected:
        label = _provider_label(provider)
        cells = [{
            "name": "剩余",
            "value": f"<font color='green'>**{fields.get('third_party_weekly_remaining', '未知')}**</font>",
        }]
        if old_fields.get("third_party_weekly_remaining"):
            cells[0]["note"] = f"<font color='grey'>重置前 {old_fields['third_party_weekly_remaining']}</font>"
        next_reset = _reset_phrase(fields, "third_party_weekly_reset_at")
        if next_reset:
            cells.append({"name": "下次重置", "value": f"**{next_reset}**"})
        moment = datetime.fromisoformat(captured_at).astimezone(_display_tz())
        await _notify(
            "quota.reset",
            f"{label['name']} Claude/GPT 周额度已重置",
            subtitle=f"检测于 {moment:%Y/%m/%d %H:%M} · {TZ_LABEL}",
            level="warn",
            tags=[{"text": "周额度", "color": "orange"}],
            segments=[
                {"kind": "text", "text": f"**♻️ {label['name']} Claude/GPT 周额度**"},
                {"kind": "fields", "fields": cells},
            ],
            screenshot_paths=[Path(screenshot_path)] if screenshot_path and Path(screenshot_path).is_file() else [],
            dedup_key=f"quota:third_party_weekly_reset:{provider}:{fields.get('third_party_weekly_reset_at','')}",
        )
    if limit_reset_detected:
        label = _provider_label(provider)
        resets_avail = fields.get("resets_available", 1)
        cells = [{
            "name": "可用次数",
            "value": f"<font color='green'>**{resets_avail} 次**</font>",
        }]
        old_avail = old_fields.get("resets_available")
        if old_avail is not None:
            cells[0]["note"] = f"<font color='grey'>之前 {old_avail} 次</font>"
        expires_phrase = _reset_phrase(fields, "resets_expires_at")
        resets_type = fields.get("resets_type") or "可用于恢复 5 小时或周限额"
        if expires_phrase:
            cells.append({
                "name": "到期时间",
                "value": f"**{expires_phrase}**",
                "note": f"<font color='grey'>{resets_type}</font>",
            })
        elif fields.get("resets_expires_at"):
            cells.append({
                "name": "到期时间",
                "value": f"**{fields['resets_expires_at']}**",
                "note": f"<font color='grey'>{resets_type}</font>",
            })
        moment = datetime.fromisoformat(captured_at).astimezone(_display_tz())
        await _notify(
            "quota.limit_reset",
            f"{label['name']} 获得新重置额度",
            subtitle=f"检测于 {moment:%Y/%m/%d %H:%M} · {TZ_LABEL}",
            level="warn",
            tags=[{"text": "重置额度", "color": "green"}],
            segments=[
                {"kind": "text", "text": f"**🎁 {label['name']} 重置额度已到账**"},
                {"kind": "fields", "fields": cells},
            ],
            screenshot_paths=[screenshot_path] if screenshot_path else [],
            dedup_key=f"quota:limit_reset:{provider}:{resets_avail}:{fields.get('resets_expires_at', '')}",
        )
    if PAGE_HIBERNATE and result.get("status") in ("healthy", "partial"):
        await _hibernate_page(page, provider)
    else:
        await _purge_page_memory(page)
    return result


async def _hibernate_page(page: Any, target: dict[str, Any] | str) -> None:
    """将已完成采集的标签页引导至轻量休眠占位页，卸载重型 SPA 并触发 Native/V8 垃圾回收。

    此举兼顾内存释放与登录态安全：
    1. 卸载 ChatGPT / Claude / X 沉重的 React 虚拟 DOM、状态堆及长连接，渲染进程内存从 ~200MB 降至 ~20MB；
    2. 保持 Chrome 进程和 Browser Profile（Cookie、LocalStorage、TLS 指纹）持续存活，避免冷启动触发 Cloudflare 质询盾；
    3. URL 使用 about:blank#quota-target=<id>，保留 target 锚点，下轮轮询可精准唤醒复用；
    4. 渲染轻量深色提示卡，在 noVNC 桌面提供良好的可观测性。
    """
    provider = target if isinstance(target, str) else target.get("id", "")
    target_obj = get_target_by_id(provider) if isinstance(target, str) else target
    name = target_obj.get("name", provider) if isinstance(target_obj, dict) else provider

    try:
        blank_url = f"about:blank#quota-target={provider}"
        await page.goto(blank_url, timeout=10_000)

        label = _provider_label(provider)
        title_text = f"[休眠] {label.get('name', name)}"
        html_body = (
            '<div style="background:#1e293b;border:1px solid #334155;border-radius:10px;'
            'padding:24px 36px;text-align:center;max-width:380px;box-shadow:0 10px 15px -3px rgba(0,0,0,0.5);">'
            '<div style="font-size:0.8rem;font-weight:600;color:#38bdf8;margin-bottom:6px;letter-spacing:0.05em;">AI QUOTA MONITOR</div>'
            f'<div style="font-size:1.25rem;font-weight:bold;color:#f8fafc;margin-bottom:8px;">{label.get("name", name)}</div>'
            '<div style="font-size:0.85rem;color:#94a3b8;line-height:1.5;">💤 页面已进入内存休眠<br>释放渲染进程与 DOM 内存占用</div>'
            '<div style="margin-top:16px;font-size:0.75rem;color:#64748b;">下次轮询时将自动重新载入额度页</div>'
            '</div>'
        )
        await page.evaluate(
            """({title, bodyHtml}) => {
                document.title = title;
                document.body.style.margin = '0';
                document.body.style.height = '100vh';
                document.body.style.display = 'flex';
                document.body.style.alignItems = 'center';
                document.body.style.justifyContent = 'center';
                document.body.style.backgroundColor = '#0b1220';
                document.body.style.fontFamily = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';
                document.body.innerHTML = bodyHtml;
            }""",
            {"title": title_text, "bodyHtml": html_body},
        )
    except Exception as exc:
        LOG.debug("failed to set hibernate placeholder for %s: %s", provider, exc)

    await _purge_page_memory(page)


def _page_matches(p: Any, target: dict[str, Any] | str) -> bool:
    return url_matches_target(str(getattr(p, "url", "")), target)


def _find_page(pages: list[Any], target: dict[str, Any] | str) -> Any | None:
    """按 target 找已经开着的标签页。"""
    return next((p for p in pages if _page_matches(p, target)), None)


def _needs_wake_navigation(current_url: str, target: dict[str, Any]) -> bool:
    """判断标签页在采集前是否需要从休眠页或偏离页导航回目标 URL。"""
    lowered = str(current_url or "").strip().lower()
    if not lowered or "about:blank" in lowered:
        return True
    kind = str(target.get("kind") or provider_kind(str(target.get("id") or "")))
    if kind == "claude":
        return "#settings/usage" not in lowered
    if kind == "codex":
        return "/codex/cloud/settings/" not in lowered
    if kind == "gemini":
        return "gemini.google.com/usage" not in lowered
    if kind == "agy":
        return "antigravity.google.com/remote" not in lowered or "settingsscreen=usage" not in lowered
    if kind == "x":
        provider = str(target.get("id") or "")
        handle = str(target.get("account") or _x_handle(provider)).strip().lstrip("@").lower()
        if handle:
            return not re.search(rf"x\.com/{re.escape(handle)}/?(?:$|[?#])", lowered)
        return "x.com/" not in lowered
    return False


async def _run() -> None:
    global _last_cycle_progress
    # 关键安全边界：在 ATTACH_ENABLED 出现前，浏览器存在但 Playwright/CDP 不接管。
    # 首次启动等待 Chrome CDP 端口就绪（最多 15s），避免第 0 秒 ECONNREFUSED 导致空等一整轮周期。
    for _ in range(30):
        if _stop.is_set():
            return
        enabled_ports = [int(i["port"]) for i in get_browser_instances() if i.get("enabled", True)]
        if not enabled_ports or all(_check_cdp_port(p) for p in enabled_ports):
            break
        await asyncio.sleep(0.5)

    while not _stop.is_set():
        if not ENABLE_FILE.exists():
            await asyncio.sleep(5)
            continue
        _wake_event.clear()
        _last_cycle_progress = time.time()
        reap_zombies()
        try:
            targets = get_active_targets()
            captured: list[dict[str, Any]] = []
            targets_by_cdp: dict[str, list[dict[str, Any]]] = {}
            for t in targets:
                targets_by_cdp.setdefault(t["cdp_url"], []).append(t)

            if targets_by_cdp:
                async with async_playwright() as pw:
                    for cdp_url, acc_list in targets_by_cdp.items():
                        try:
                            browser = await pw.chromium.connect_over_cdp(cdp_url, timeout=30_000)
                            context = browser.contexts[0] if browser.contexts else None
                            if context is None:
                                LOG.warning("CDP endpoint %s has no browser context", cdp_url)
                                continue
                            pages = list(context.pages)
                            claimed_pages: list[Any] = []
                            for target in acc_list:
                                _last_cycle_progress = time.time()
                                provider = target["id"]
                                url = target["url"]
                                matching = [p for p in pages if _page_matches(p, target)]
                                if not matching:
                                    reusable_blank = next(
                                        (
                                            p for p in pages
                                            if p not in claimed_pages
                                            and str(getattr(p, "url", "")).strip().lower() == "about:blank"
                                        ),
                                        None,
                                    )
                                    if reusable_blank is not None:
                                        page = reusable_blank
                                    else:
                                        page = await context.new_page()
                                        pages.append(page)
                                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                                else:
                                    page = matching[0]
                                    # 保持浏览器单一标签页不变量：自动清理多余的同源重复页
                                    for dup in matching[1:]:
                                        try:
                                            await dup.close()
                                            if dup in pages:
                                                pages.remove(dup)
                                        except Exception:
                                            pass
                                claimed_pages.append(page)
                                if _needs_wake_navigation(page.url, target):
                                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                                captured.append(await _capture(page, provider))
                                _last_cycle_progress = time.time()

                            # 自动清理孤儿/未认领标签页：保证每个浏览器实例仅保留活跃目标独占标签页
                            for extra_page in list(context.pages):
                                if extra_page not in claimed_pages:
                                    try:
                                        extra_url = str(getattr(extra_page, "url", ""))
                                        LOG.info("cleaning up orphan/duplicate page on %s: %s", cdp_url, extra_url)
                                        await extra_page.close()
                                        if extra_page in pages:
                                            pages.remove(extra_page)
                                    except Exception as close_err:
                                        LOG.debug("failed to close orphan page: %s", close_err)
                        except Exception as cdp_err:
                            LOG.warning("cycle for cdp endpoint %s failed: %s: %s", cdp_url, type(cdp_err).__name__, cdp_err)
            if captured:
                await _maybe_daily_report(captured)
            # CDP attach 的 browser.close() 会关闭用户仍需查看的 Chrome；
            # async with 退出时只结束 Playwright 连接，浏览器进程和手工登录态保持不动。
        except Exception as exc:
            LOG.warning("monitor cycle failed: %s: %s", type(exc).__name__, exc)
        finally:
            reap_zombies()
            _last_cycle_progress = time.time()

        delay = random.uniform(POLL_MIN, POLL_MAX) * 60
        end_time = time.time() + delay
        while time.time() < end_time and not _stop.is_set():
            if _wake_event.is_set():
                _wake_event.clear()
                break
            step = min(5.0, max(0.5, end_time - time.time()))
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=step)
                _wake_event.clear()
                break
            except asyncio.TimeoutError:
                pass
            _last_cycle_progress = time.time()


def _watch_segments(item: dict[str, Any]) -> list[dict[str, Any]]:
    """日报里的观察位：只写最近一条命中关键词的帖子，没有就写一句「无」。

    这一行的作用是让人知道**观察位还活着**——完全不渲染的话，采集挂了在日报上看不出来。
    """
    fields = item.get("fields") or {}
    posts = fields.get("posts") or []
    hits = alertable_posts(posts, datetime.now(timezone.utc),
                           keywords=X_KEYWORDS, max_age_hours=24.0)
    account = _x_handle(str(item.get("provider") or ""), fields)
    head = f"**📣 @{account}**"
    if not hits:
        return [{"kind": "text", "text": f"{head}　<font color='grey'>24h 内无重置相关动态</font>"}]
    latest = hits[-1]
    body = latest["text"].replace("\n", " ")
    if len(body) > 160:
        body = body[:160] + "…"
    segs = [{"kind": "text", "text": f"{head}　{body}"}]
    zh_body = (latest.get("text_zh") or "").replace("\n", " ")
    if zh_body:
        if len(zh_body) > 160:
            zh_body = zh_body[:160] + "…"
        segs.append({"kind": "text", "text": f"<font color='grey'>翻译：{zh_body}</font>"})
    if note := _watch_note(latest):
        segs.append({"kind": "text", "text": note})
    return segs


REPORT_META_KEY = "last_daily_report"


async def _maybe_daily_report(captured: list[dict[str, Any]]) -> None:
    slots = [item.strip() for item in os.getenv("QUOTA_REPORT_TIMES", "08:00,13:00,20:00").split(",")]
    # ⚠️ 该写法自 2026-09-07 起改正：这里原本取 datetime.now().astimezone()，容器没设 TZ
    # 就是 UTC，于是 08:00/13:00/20:00 三档实际落在 16:00/21:00/04:00 (SGT)——文档写的
    # 「早/中/晚」，收到的却是下午、深夜和凌晨（09-06 那条日报 20:00 档 04:21 才到）。
    # 报表时刻必须按展示时区判，日期键同理，否则跨零点还会多发一次。
    now = datetime.now(tz=_display_tz())
    slot = pick_report_slot(now, slots)
    key = f"{now.date()}:{slot}" if slot else ""
    if not slot:
        return
    # 「本日已发到哪一档」落库：只放进程内的话，容器每重启一次就补发一遍。
    conn = _db()
    try:
        if get_meta(conn, REPORT_META_KEY) == key:
            return
        set_meta(conn, REPORT_META_KEY, key)
    finally:
        conn.close()
    # ⚠️ 观察位不能进 _provider_segments：那个函数按「5h + 周额度」两格排版，
    # 传一条没有额度字段的记录进去会渲染出两格「暂无数据」。
    active_ids = [t["id"] for t in get_active_targets()]
    quota_items = [item for item in captured if provider_kind(item["provider"]) != "x" and item["provider"] != X_PROVIDER]
    quota_items.sort(key=lambda x: active_ids.index(x["provider"]) if x["provider"] in active_ids else 999)
    watch_items = [item for item in captured if provider_kind(item["provider"]) == "x" or item["provider"] == X_PROVIDER]
    trend_paths: list[Path] = []
    shot_paths: list[Path] = []
    conn_rep = _db()
    try:
        groups = build_account_groups(get_active_targets())
        quota_by_id = {item["provider"]: item for item in quota_items}
        emitted_group_providers: set[str] = set()
        for grp in groups:
            grp_providers = [pid for pid in grp["providers"] if pid in quota_by_id]
            if not grp_providers:
                continue
            emitted_group_providers.update(grp_providers)
            try:
                specs = _group_series_specs(grp)
                trend_bytes = generate_multi_series_trend_chart(
                    conn=conn_rep,
                    series_specs=specs,
                    title=f"{grp['title']} · 额度趋势",
                    days=RETENTION_DAYS,
                    tz=_display_tz(),
                )
                safe_gid = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(grp["id"]))
                trend_path = SCREENSHOT_DIR / f"group-{safe_gid}-trend.png"
                trend_path.write_bytes(trend_bytes)
                trend_paths.append(trend_path)
            except Exception as trend_err:
                LOG.warning("failed to generate group trend chart for %s: %s", grp["id"], trend_err)
        for item in quota_items:
            provider = item["provider"]
            if provider not in emitted_group_providers:
                try:
                    trend_bytes = generate_weekly_trend_chart(
                        provider=provider,
                        conn=conn_rep,
                        title_label=_provider_label(provider).get("name", provider),
                        days=RETENTION_DAYS,
                        tz=_display_tz(),
                    )
                    trend_path = SCREENSHOT_DIR / f"{provider}-trend.png"
                    trend_path.write_bytes(trend_bytes)
                    trend_paths.append(trend_path)
                except Exception as trend_err:
                    LOG.warning("failed to generate trend chart for %s: %s", provider, trend_err)
            if item.get("screenshot_path"):
                p = Path(item["screenshot_path"])
                if p.is_file():
                    shot_paths.append(p)
    finally:
        conn_rep.close()
    paths = trend_paths + shot_paths
    stamp = now
    segments = [seg for item in quota_items for seg in _provider_segments(item)]
    for item in watch_items:
        segments.extend(_watch_segments(item))
    unhealthy = [_provider_label(item["provider"]).get("name", item["provider"]) for item in captured if item.get("status") != "healthy"]
    if unhealthy:
        segments.append({
            "kind": "text",
            "text": f"<font color='red'>⚠️</font> 采集异常：{'、'.join(unhealthy)}，以截图为准。",
        })
    tags = [
        {"text": _provider_label(item["provider"]).get("name", item["provider"]),
         "color": _provider_label(item["provider"]).get("tag_color", "blue")}
        for item in captured
    ][:3]
    await _notify(
        "quota.daily_report",
        "AI 额度日报",
        subtitle=f"截至 {stamp:%Y/%m/%d %H:%M} · {TZ_LABEL}",
        tags=tags,
        segments=segments,
        screenshot_paths=paths,
        dedup_key=f"quota:daily_report:{now.date()}:{slot}",
    )


@app.on_event("startup")
async def startup() -> None:
    global _task, _main_loop
    _main_loop = asyncio.get_running_loop()
    _stop.clear()
    _task = asyncio.create_task(_run())


@app.on_event("shutdown")
async def shutdown() -> None:
    _stop.set()
    if _task:
        _task.cancel()


def _check_cdp_port(port: int) -> bool:
    try:
        try:
            return bool(_cdp_ready(port))
        except TypeError:
            return bool(_cdp_ready())
    except Exception:  # noqa: BLE001
        return False


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    instances = get_browser_instances()
    enabled_ports = sorted(int(inst["port"]) for inst in instances if inst.get("enabled", True))
    disabled_ports = sorted(int(inst["port"]) for inst in instances if not inst.get("enabled", True))
    port_statuses: dict[str, bool] = {str(p): _check_cdp_port(p) for p in enabled_ports}

    cdp_ready = all(port_statuses.values()) if enabled_ports else True
    task_alive = True
    task_stalled = False
    task_error: str | None = None

    if ENABLE_FILE.exists() and _task is not None:
        if _task.done():
            task_alive = False
            if not _task.cancelled():
                try:
                    exc = _task.exception()
                    if exc is not None:
                        task_error = f"{type(exc).__name__}: {exc}"
                except Exception:
                    pass
        elif _last_cycle_progress > 0:
            stall_threshold = (POLL_MAX * 60) + 600
            if (time.time() - _last_cycle_progress) > stall_threshold:
                task_stalled = True

    all_ready = cdp_ready and task_alive and not task_stalled
    result: dict[str, Any] = {
        "ok": all_ready,
        "attach_enabled": ENABLE_FILE.exists(),
        "browser_cdp": cdp_ready,
        "browser_cdp_ports": port_statuses,
        "disabled_browser_ports": [str(p) for p in disabled_ports],
        "task_alive": task_alive,
        "task_stalled": task_stalled,
        "db": str(DB_PATH),
    }
    if task_error:
        result["task_error"] = task_error
    if _last_cycle_progress > 0:
        result["last_cycle_progress_ago_seconds"] = int(time.time() - _last_cycle_progress)

    if not all_ready:
        raise HTTPException(status_code=503, detail=result)
    return result


@app.post("/v1/monitor/enable")
@app.post("/v1/quota/monitor/enable")
def enable_monitor() -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ENABLE_FILE.touch()
    _trigger_wake()
    return {"ok": True, "attach_enabled": True}


@app.post("/v1/monitor/disable")
@app.post("/v1/quota/monitor/disable")
def disable_monitor() -> dict[str, Any]:
    ENABLE_FILE.unlink(missing_ok=True)
    return {"ok": True, "attach_enabled": False}


def _build_control_snapshot() -> dict[str, Any]:
    """汇总全局采集开关、各浏览器容器实例及各监控目标的统一控制状态。"""
    all_targets, _, instances, _ = resolve_runtime_topology(data_dir=DATA_DIR, profile_dir=str(PROFILE_DIR))
    latest_by_provider: dict[str, tuple[str, str]] = {}
    if DB_PATH.is_file():
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT provider, status, captured_at FROM captures "
                "WHERE id IN (SELECT MAX(id) FROM captures GROUP BY provider)"
            ).fetchall()
            for row in rows:
                latest_by_provider[str(row["provider"])] = (str(row["status"]), str(row["captured_at"]))
        finally:
            conn.close()

    enriched_targets: list[dict[str, Any]] = []
    for t in all_targets:
        latest_status, latest_captured_at = latest_by_provider.get(t["id"], (None, None))
        enriched_targets.append({
            "id": t["id"],
            "kind": t["kind"],
            "name": t["name"],
            "icon": t.get("icon", "•"),
            "cdp_port": t["cdp_port"],
            "url": t.get("url", ""),
            "enabled": bool(t.get("enabled", True)),
            "config_enabled": bool(t.get("config_enabled", True)),
            "browser_enabled": bool(t.get("browser_enabled", True)),
            "effective_enabled": bool(t.get("effective_enabled", True)),
            "has_override": bool(t.get("has_override", False)),
            "is_custom": bool(t.get("is_custom", False)),
            "latest_status": latest_status,
            "latest_captured_at": latest_captured_at,
        })

    enriched_browsers: list[dict[str, Any]] = []
    for inst in instances:
        port = int(inst["port"])
        cdp_ready = _check_cdp_port(port) if inst.get("enabled", True) else False
        running = cdp_ready or is_browser_running(port)
        enriched_browsers.append({
            **inst,
            "running": running,
            "cdp_ready": cdp_ready,
        })

    return {
        "attach_enabled": ENABLE_FILE.exists(),
        "targets": enriched_targets,
        "browsers": enriched_browsers,
        "generated_at": _utc_now(),
    }


@app.get("/v1/quota/control")
def get_control_status() -> dict[str, Any]:
    return _build_control_snapshot()


def _set_target_enabled(target_id: str, enabled: bool) -> dict[str, Any]:
    all_targets = get_all_targets()
    target = next((t for t in all_targets if t["id"] == target_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"unknown target: {target_id}")

    state = load_control_state(_control_state_path())
    state["targets"][target_id] = enabled
    save_control_state(_control_state_path(), state)

    closed_tabs = 0
    if not enabled:
        port = int(target["cdp_port"])
        remaining_active = [
            t for t in get_active_targets()
            if int(t["cdp_port"]) == port and t["id"] != target_id
        ]
        active_kinds = {str(t["kind"]) for t in remaining_active}
        closed_tabs = close_target_tabs_via_cdp(port, target, active_kinds_on_port=active_kinds)
    else:
        _trigger_wake()

    return {
        "ok": True,
        "target_id": target_id,
        "enabled": enabled,
        "closed_tabs": closed_tabs,
        "control": _build_control_snapshot(),
    }


class AddXTargetRequest(BaseModel):
    handle: str
    name: str = ""
    cdp_port: int = 9224


@app.post("/v1/quota/targets/x")
def add_x_watch_target(req: AddXTargetRequest) -> dict[str, Any]:
    handle = normalize_x_handle(req.handle)
    if not handle or not re.fullmatch(r"[A-Za-z0-9_]{1,30}", handle):
        raise HTTPException(status_code=400, detail="invalid X handle")

    instances = get_browser_instances()
    known_ports = {int(inst["port"]) for inst in instances}
    port = int(req.cdp_port or 9224)
    if known_ports and port not in known_ports:
        raise HTTPException(status_code=404, detail=f"unknown browser port: {port}")

    target = make_x_target(handle, port=port, name=req.name, is_custom=True)
    target_id = target["id"]
    state = load_control_state(_control_state_path())

    extra_targets = [
        item for item in (state.get("extra_targets") or [])
        if str(item.get("id") or "").lower() != target_id.lower()
    ]
    builtin_non_custom = [
        t for t in get_all_targets()
        if not t.get("is_custom") and t["id"].lower() == target_id.lower()
    ]
    if not builtin_non_custom:
        extra_targets.append(target)
        state["extra_targets"] = extra_targets

    state["targets"][target_id] = True
    save_control_state(_control_state_path(), state)
    _trigger_wake()
    return {
        "ok": True,
        "target_id": target_id,
        "target": target,
        "control": _build_control_snapshot(),
    }


@app.delete("/v1/quota/targets/{target_id}")
def delete_custom_target(target_id: str) -> dict[str, Any]:
    state = load_control_state(_control_state_path())
    extra_targets = list(state.get("extra_targets") or [])
    removed = next((item for item in extra_targets if str(item.get("id")) == target_id), None)
    if removed is None:
        all_targets = get_all_targets()
        if any(t["id"] == target_id for t in all_targets):
            raise HTTPException(status_code=400, detail=f"cannot delete built-in target: {target_id}")
        raise HTTPException(status_code=404, detail=f"unknown target: {target_id}")

    state["extra_targets"] = [item for item in extra_targets if str(item.get("id")) != target_id]
    state["targets"].pop(target_id, None)
    save_control_state(_control_state_path(), state)

    port = int(removed.get("cdp_port") or 9224)
    closed_tabs = close_target_tabs_via_cdp(port, removed, active_kinds_on_port=set())
    return {
        "ok": True,
        "target_id": target_id,
        "closed_tabs": closed_tabs,
        "control": _build_control_snapshot(),
    }


@app.post("/v1/quota/targets/{target_id}/enable")
def enable_target(target_id: str) -> dict[str, Any]:
    return _set_target_enabled(target_id, True)


@app.post("/v1/quota/targets/{target_id}/disable")
def disable_target(target_id: str) -> dict[str, Any]:
    return _set_target_enabled(target_id, False)


def _set_browser_enabled(port: int, enabled: bool) -> dict[str, Any]:
    instances = get_browser_instances()
    target_inst = next((inst for inst in instances if int(inst["port"]) == int(port)), None)
    if target_inst is None:
        raise HTTPException(status_code=404, detail=f"unknown browser port: {port}")

    state = load_control_state(_control_state_path())
    state["browsers"][str(port)] = enabled
    save_control_state(_control_state_path(), state)

    if enabled:
        refreshed = next(
            (inst for inst in get_browser_instances() if int(inst["port"]) == int(port)),
            target_inst,
        )
        try:
            action = start_browser_instance(refreshed)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        _trigger_wake()
    else:
        action = stop_browser_instance(port)

    return {
        "ok": True,
        "port": port,
        "enabled": enabled,
        "action": action,
        "control": _build_control_snapshot(),
    }


@app.post("/v1/quota/browsers/{port}/enable")
def enable_browser(port: int) -> dict[str, Any]:
    return _set_browser_enabled(port, True)


@app.post("/v1/quota/browsers/{port}/disable")
def disable_browser(port: int) -> dict[str, Any]:
    return _set_browser_enabled(port, False)


@app.post("/v1/quota/control/reset")
def reset_control_overrides() -> dict[str, Any]:
    state = load_control_state(_control_state_path())
    save_control_state(
        _control_state_path(),
        {"targets": {}, "browsers": {}, "extra_targets": state.get("extra_targets") or []},
    )
    _trigger_wake()
    return {"ok": True, "control": _build_control_snapshot()}


@app.post("/v1/quota/collect")
def trigger_collect_now() -> dict[str, Any]:
    """立即唤醒后台采集循环执行新一轮采集。"""
    _trigger_wake()
    return {"ok": True, "attach_enabled": ENABLE_FILE.exists()}


@app.get("/manage", response_class=HTMLResponse)
@app.get("/v1/quota/manage", response_class=HTMLResponse)
def manage_page() -> HTMLResponse:
    if not MANAGE_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="manage page not found")
    return HTMLResponse(content=MANAGE_HTML_PATH.read_text(encoding="utf-8"))


def _quota_public(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "used": fields.get("used"),
        "remaining": fields.get("remaining"),
        "weekly_used": fields.get("weekly_used_percent"),
        "weekly_remaining": fields.get("weekly_remaining"),
        "monthly_used": fields.get("monthly_used_percent"),
        "monthly_remaining": fields.get("monthly_remaining"),
        "third_party_used": fields.get("third_party_used"),
        "third_party_remaining": fields.get("third_party_remaining"),
        "third_party_weekly_used": fields.get("third_party_weekly_used_percent"),
        "third_party_weekly_remaining": fields.get("third_party_weekly_remaining"),
        "third_party_reset_at": fields.get("third_party_reset_at"),
        "third_party_reset_at_iso": fields.get("third_party_reset_at_iso"),
        "third_party_weekly_reset_at": fields.get("third_party_weekly_reset_at"),
        "third_party_weekly_reset_at_iso": fields.get("third_party_weekly_reset_at_iso"),
        "plan": fields.get("plan"),
        "credits_remaining": fields.get("credits_remaining"),
        "resets_available": fields.get("resets_available"),
        "resets_expires_at": fields.get("resets_expires_at"),
        "resets_expires_at_iso": fields.get("resets_expires_at_iso"),
        "resets_type": fields.get("resets_type"),
        "unit": "%" if any("%" in str(v) for v in fields.values()) else "",
        "window": fields.get("window", ""),
        "reset_at": fields.get("reset_at"),
        "weekly_reset_at": fields.get("weekly_reset_at"),
        "monthly_reset_at": fields.get("monthly_reset_at"),
        # 归一化后的绝对时间；前端优先用它，拿不到时才回退显示原始字符串。
        "reset_at_iso": fields.get("reset_at_iso"),
        "weekly_reset_at_iso": fields.get("weekly_reset_at_iso"),
        "monthly_reset_at_iso": fields.get("monthly_reset_at_iso"),
        "session_state": fields.get("session_state"),
        # 观察位的字段；额度 provider 这两项为 None，前端据此区分要渲染哪种卡片。
        "account": fields.get("account"),
        "posts": fields.get("posts"),
    }


def _shot_url(row: Any) -> str | None:
    """只有截图文件真的还在，才给看板 URL。

    ⚠️ 采集失败或截图超时的记录以前照样带 ``screenshot_url``，看板的 ``<img>`` 拿到 404，
    页面上就是一排碎图（2026-09-08 实测 codex 那一列）。过期清理也会删文件、留不住的
    历史行同理，所以判据是**文件存在**，不是路径非空。
    """
    path = row["screenshot_path"]
    if not path or not Path(path).is_file():
        return None
    return f"{PUBLIC_API_PREFIX}/captures/{row['id']}/screenshot"


def _serialize_capture_row(row: Any, *, include_text: bool = False) -> dict[str, Any]:
    fields = json.loads(row["fields_json"] or "{}")
    public = _quota_public(fields)
    label_info = _provider_label(row["provider"])
    shot = _shot_url(row)
    item_data: dict[str, Any] = {
        "id": row["id"],
        "provider": row["provider"],
        "captured_at": row["captured_at"],
        "status": row["status"],
        "used": fields.get("used"),
        "remaining": fields.get("remaining"),
        "unit": "%" if any("%" in str(v) for v in fields.values()) else "",
        "window": fields.get("window", ""),
        "reset_at": fields.get("reset_at"),
        "screenshot_url": shot,
        "confidence": row["confidence"],
        "error": row["error"],
        "label": label_info.get("name", row["provider"]),
        "icon": label_info.get("icon", "•"),
        "color": label_info.get("color", "grey"),
        "fields": fields,
    }
    if include_text:
        item_data["screenshot_captured_at"] = row["captured_at"]
        item_data["text"] = row["text"]
    item_data.update(public)
    item_data["card"] = build_quota_card(item_data)
    return item_data


def _disabled_target_ids() -> set[str]:
    return {t["id"] for t in get_all_targets() if not t.get("effective_enabled", True)}


def _provider_series_defs(target: dict[str, Any]) -> list[dict[str, Any]]:
    pid = str(target["id"])
    kind = str(target.get("kind") or provider_kind(pid))
    if kind == "agy":
        return [
            {
                "provider": pid,
                "key": "primary",
                "label": "AGY · Gemini",
                "color": SERIES_COLORS["agy"],
                "remaining_key": "weekly_remaining",
                "used_key": "weekly_used_percent",
            },
            {
                "provider": pid,
                "key": "third_party",
                "label": "AGY · Claude/GPT",
                "color": SERIES_COLORS["agy_third_party"],
                "remaining_key": "third_party_weekly_remaining",
                "used_key": "third_party_weekly_used_percent",
            },
        ]
    label_map = {
        "codex": "Codex",
        "claude": "Claude",
        "gemini": "Gemini 网页",
    }
    return [{
        "provider": pid,
        "key": "primary",
        "label": label_map.get(kind, str(target.get("name") or pid)),
        "color": SERIES_COLORS.get(kind, "#77b5ff"),
        "remaining_key": "auto",
        "used_key": "auto",
    }]


def build_account_groups(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按配置中的 group 字段把同一账号下的多个额度目标聚合为账号卡片分组（X 观察位不参与归组）。"""
    groups: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for t in targets:
        kind = str(t.get("kind") or provider_kind(str(t["id"])))
        if kind == "x":
            continue
        raw_group = str(t.get("group") or "").strip()
        gid = raw_group or str(t["id"])
        title = raw_group or str(t.get("name") or t["id"])
        if gid not in by_id:
            entry: dict[str, Any] = {
                "id": gid,
                "title": title,
                "is_grouped": bool(raw_group),
                "providers": [],
                "series": [],
                "trend_url": f"{PUBLIC_API_PREFIX}/groups/{urllib.parse.quote(gid, safe='')}/trend.png",
            }
            by_id[gid] = entry
            groups.append(entry)
        entry = by_id[gid]
        entry["providers"].append(str(t["id"]))
        entry["series"].extend(_provider_series_defs(t))
    return groups


def _group_series_specs(group: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "provider": s["provider"],
            "label": s["label"],
            "color": s["color"],
            "remaining_key": s.get("remaining_key", "auto"),
            "used_key": s.get("used_key", "auto"),
        }
        for s in (group.get("series") or [])
    ]


@app.get("/v1/quota/latest")
def latest(include_disabled: bool = False) -> dict[str, Any]:
    conn = _db()
    rows = conn.execute("SELECT * FROM captures WHERE id IN (SELECT MAX(id) FROM captures GROUP BY provider)").fetchall()
    conn.close()
    disabled_ids = set() if include_disabled else _disabled_target_ids()
    providers: dict[str, Any] = {}
    for row in rows:
        if row["provider"] in disabled_ids:
            continue
        providers[row["provider"]] = _serialize_capture_row(row, include_text=True)
    targets = get_all_targets() if include_disabled else get_active_targets()
    active_ids = [t["id"] for t in targets]
    return {
        "providers": providers,
        "provider_order": active_ids,
        "account_groups": build_account_groups(targets),
        "generated_at": _utc_now(),
    }


@app.get("/v1/quota/history")
def history(limit: int = 100, include_disabled: bool = False) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    conn = _db()
    rows = conn.execute("SELECT * FROM captures ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    disabled_ids = set() if include_disabled else _disabled_target_ids()
    targets = get_all_targets() if include_disabled else get_active_targets()
    active_ids = [t["id"] for t in targets]
    result: dict[str, list[dict[str, Any]]] = {name: [] for name in active_ids}
    for name in PROVIDERS:
        if name not in result and name not in disabled_ids:
            result[name] = []
    for row in rows:
        if row["provider"] in disabled_ids:
            continue
        result.setdefault(row["provider"], []).append(_serialize_capture_row(row, include_text=False))
    return {
        "providers": result,
        "provider_order": active_ids,
        "account_groups": build_account_groups(targets),
        "generated_at": _utc_now(),
    }


@app.get("/v1/quota/notifications")
def list_notifications(
    limit: int = 50,
    event: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    clauses: list[str] = []
    params: list[Any] = []
    if event:
        clauses.append("event = ?")
        params.append(event.strip())
    if status:
        clauses.append("status = ?")
        params.append(status.strip())
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    conn = _db()
    try:
        rows = conn.execute(
            f"SELECT * FROM notifications {where}ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    finally:
        conn.close()
    items = [_serialize_notification_row(row) for row in rows]
    return {"notifications": items, "count": len(items), "generated_at": _utc_now()}


@app.get("/v1/quota/captures/{capture_id}/screenshot")
@app.get("/console/quota/api/captures/{capture_id}/screenshot")
def screenshot(capture_id: int) -> FileResponse:
    conn = _db()
    row = conn.execute("SELECT screenshot_path FROM captures WHERE id=?", (capture_id,)).fetchone()
    conn.close()
    if not row or not row["screenshot_path"] or not Path(row["screenshot_path"]).is_file():
        raise HTTPException(status_code=404, detail="screenshot not found")
    return FileResponse(row["screenshot_path"], media_type="image/png")


@app.get("/v1/quota/providers/{provider}/trend.png")
@app.get("/console/quota/api/providers/{provider}/trend.png")
def provider_trend(provider: str, days: int = 7) -> Response:
    days = max(1, min(days, 30))
    conn = _db()
    try:
        label = _provider_label(provider).get("name", provider)
        if provider_kind(provider) == "agy":
            png_bytes = generate_multi_series_trend_chart(
                conn=conn,
                series_specs=[
                    {
                        "provider": provider,
                        "label": "AGY · Gemini",
                        "color": SERIES_COLORS["agy"],
                        "remaining_key": "weekly_remaining",
                        "used_key": "weekly_used_percent",
                    },
                    {
                        "provider": provider,
                        "label": "AGY · Claude/GPT",
                        "color": SERIES_COLORS["agy_third_party"],
                        "remaining_key": "third_party_weekly_remaining",
                        "used_key": "third_party_weekly_used_percent",
                    },
                ],
                title=f"{label} · 周限额趋势",
                days=days,
                tz=_display_tz(),
            )
        else:
            png_bytes = generate_weekly_trend_chart(
                provider=provider,
                conn=conn,
                title_label=label,
                days=days,
                tz=_display_tz(),
            )
        return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-cache, max-age=60"})
    finally:
        conn.close()


@app.get("/v1/quota/groups/{group_id}/trend.png")
@app.get("/console/quota/api/groups/{group_id}/trend.png")
def group_trend(group_id: str, days: int = 7) -> Response:
    days = max(1, min(days, 30))
    targets = get_active_targets()
    groups = build_account_groups(targets)
    group = next((g for g in groups if g["id"] == group_id), None)
    if group is None:
        all_groups = build_account_groups(get_all_targets())
        group = next((g for g in all_groups if g["id"] == group_id), None)
    if group is None:
        raise HTTPException(status_code=404, detail=f"unknown group: {group_id}")
    conn = _db()
    try:
        png_bytes = generate_multi_series_trend_chart(
            conn=conn,
            series_specs=_group_series_specs(group),
            title=f"{group['title']} · 额度综合趋势",
            days=days,
            tz=_display_tz(),
        )
        return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-cache, max-age=60"})
    finally:
        conn.close()
