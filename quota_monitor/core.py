"""纯函数与持久化辅助，供 quota-monitor API 使用。

这里不包含浏览器控制；登录和验证永远由 noVNC 人工完成，采集器只在
``ATTACH_ENABLED`` 明确开启后读取页面。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def reset_candidate(current: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    if not previous:
        return False
    now, old = current.get("fields", {}), previous.get("fields", {})
    if current.get("status") != "healthy" or previous.get("status") != "healthy":
        return False
    if now.get("reset_at") and old.get("reset_at") and now["reset_at"] != old["reset_at"]:
        return True
    try:
        remaining = float(str(now["remaining"]).replace(",", "").rstrip("%"))
        old_remaining = float(str(old["remaining"]).replace(",", "").rstrip("%"))
    except (KeyError, TypeError, ValueError):
        return False
    try:
        limit = float(str(now.get("limit", old.get("limit"))).replace(",", "").rstrip("%"))
    except (TypeError, ValueError):
        return False
    return remaining > old_remaining and remaining - old_remaining >= max(10.0, limit * 0.2)


def percent(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").rstrip("%").strip())
    except (TypeError, ValueError):
        return None


def weekly_reset_candidate(current: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Only detect weekly-window resets; 5-hour window changes are not alerts.

    ⚠️ 重置时间字符串变了**不足以**判定重置。2026-09-07 实测：Claude 页面在会话未开始时
    不渲染 session 的 Resets 行，按出现顺序取值就把「Usage credits 每月重置」当成了周重置，
    ``weekly_reset_at`` 从 "Sat 10:00 AM" 变成 "Oct 1"，于是发出一条「周额度已重置」——
    而 ``weekly_remaining`` 全程 75% 没动过。真正的重置一定伴随剩余额度回升，判据落在剩余
    额度上，重置时间变化只作为附加条件。
    """
    return _weekly_bucket_reset_candidate(
        current,
        previous,
        remaining_key="weekly_remaining",
        reset_key="weekly_reset_at",
    )


def third_party_weekly_reset_candidate(current: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Detect weekly-window resets for Antigravity third-party (Claude & GPT) models."""
    return _weekly_bucket_reset_candidate(
        current,
        previous,
        remaining_key="third_party_weekly_remaining",
        reset_key="third_party_weekly_reset_at",
    )


def _weekly_bucket_reset_candidate(
    current: dict[str, Any],
    previous: dict[str, Any] | None,
    *,
    remaining_key: str,
    reset_key: str,
) -> bool:
    if not previous or current.get("status") != "healthy" or previous.get("status") != "healthy":
        return False
    now, old = current.get("fields", {}), previous.get("fields", {})
    remaining, old_remaining = percent(now.get(remaining_key)), percent(old.get(remaining_key))
    if remaining is None or old_remaining is None:
        return False
    delta = remaining - old_remaining
    reset_changed = bool(
        now.get(reset_key)
        and old.get(reset_key)
        and now[reset_key] != old[reset_key]
    )
    return (reset_changed and delta > 0) or delta >= 20.0


def limit_reset_candidate(current: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Only detect when new manual resets are granted or increased.

    判定是否获得了新的额度重置次数（Usage limit resets）。
    触发条件：
    1. 前后状态均为 healthy；
    2. 当前可用重置次数 > 0；
    3. 可用次数较上一轮增加（例如 0 -> 1，或 1 -> 2）；
    4. 或可用次数未变（> 0）但到期时间更新（上一批已刷新/换成了新的一批）。
    若上一轮缺失 resets_available 字段，仅当上一轮包含有效核心限额（如 weekly_remaining 或 remaining）证明为完整页面时才视作之前 0 次；若核心限额也缺失，视为残缺数据不予触发。
    使用掉重置（次数减少）或次数与到期时间不变时绝不告警。
    """
    if not previous or current.get("status") != "healthy" or previous.get("status") != "healthy":
        return False
    now_fields = current.get("fields", {})
    old_fields = previous.get("fields", {})
    now_count = int(now_fields.get("resets_available") or 0)
    if now_count <= 0:
        return False
    if "resets_available" not in old_fields:
        if not (old_fields.get("weekly_remaining") or old_fields.get("remaining")):
            return False
        old_count = 0
    else:
        old_count = int(old_fields.get("resets_available") or 0)
    if now_count > old_count:
        return True
    now_exp = now_fields.get("resets_expires_at")
    old_exp = old_fields.get("resets_expires_at")
    return bool(now_exp and old_exp and now_exp != old_exp)


# 「Resets in 5 min」「Resets at 3:59 AM」「will reset after 2:24 AM.」三种前缀都出现过，
# 引导词不属于时间本身，跟着进字段会让归一化认不出来。
_RESET_LINE = re.compile(r"resets?\s+(?:in\s+|at\s+|after\s+)?([^\n]{1,80})", re.I)
_REFRESH_LINE = re.compile(r"(?:fully\s+)?refresh(?:es)?\s+(?:in\s+|at\s+|after\s+)?([^\n.]{1,80})", re.I)
_CN_RESET_LINE = re.compile(r"(?:重置时间|将于|将在)\s*[:：]?\s*([^\n]{1,80})")
_SESSION_IDLE_PATTERNS = ("starts when a message is sent", "starts with your first message")
# 小节边界。最后一项只当边界用（credits 的重置与额度窗口无关，必须被切在外面）。
CLAUDE_SECTIONS = (
    ("session", ("current session",)),
    ("weekly", ("weekly limits", "this week")),
    ("", ("limit resets", "usage credits")),
)
GEMINI_SECTIONS = (
    ("session", ("当前用量", "current usage", "current session")),
    ("weekly", ("每周限额", "每周用量", "weekly limit", "weekly limits")),
    ("", ("使用 ai ultra", "get 5x more usage", "upgrade to ai", "升级")),
)
_CODEX_USAGE_LABELS = {
    "5-hour limit": "five_hour",
    "5 hour limit": "five_hour",
    "5-hour usage limit": "five_hour",
    "5 hour usage limit": "five_hour",
    "weekly limit": "weekly",
    "weekly usage limit": "weekly",
    "monthly usage limit": "monthly",
}


def section_resets(
    text: str, sections: tuple[tuple[str, str | tuple[str, ...]], ...]
) -> dict[str, Any]:
    """按小节边界取各窗口的重置时间，不按出现顺序取。

    ⚠️ 位置取值（``findall`` 之后 ``[0]`` 当 5 小时、``[1]`` 当周）在**某个窗口不渲染
    Resets 行**时会整体错位一格。2026-09-07 capture id=48 实证：Claude 会话未开始时显示
    "Starts when a message is sent"、没有 Resets 行，于是周重置被当成会话重置、与额度窗口
    无关的 "Usage credits" 每月重置被当成周重置，看板和飞书卡片上两个格子全错。Codex 侧
    5 小时用满前不显示自己的重置行，是同一个形状的坑。

    返回 ``{"anchored": bool, "<key>": "重置文案或 None", "blocks": {...}}``。
    """
    lowered = text.lower()
    positions: list[tuple[str, int, int]] = []
    cursor = 0
    for key, markers in sections:
        marker_candidates = (markers,) if isinstance(markers, str) else markers
        best_idx = -1
        best_len = 0
        for m in marker_candidates:
            idx = lowered.find(m.lower(), cursor)
            if idx >= 0:
                if best_idx < 0 or idx < best_idx:
                    best_idx = idx
                    best_len = len(m)
        if best_idx < 0:
            continue
        positions.append((key, best_idx, best_len))
        cursor = best_idx + best_len
    result: dict[str, Any] = {"anchored": False, "blocks": {}}
    for key, _ in sections:
        if key:
            result[key] = None
    named = [item for item in positions if item[0]]
    if len(named) < len([key for key, _ in sections if key]):
        return result
    result["anchored"] = True
    ends = [index for _, index, _ in positions[1:]] + [len(text)]
    for (key, start, _), end in zip(positions, ends):
        if not key:
            continue
        block = text[start:end]
        result["blocks"][key] = block
        match = _RESET_LINE.search(block)
        result[key] = match.group(1).strip().rstrip(".") if match else None
    return result


def claude_reset_sections(text: str) -> dict[str, Any]:
    """Claude 的会话/周重置时间，外加「会话尚未开始」这个状态。"""
    result = section_resets(text, CLAUDE_SECTIONS)
    session_block = result.get("blocks", {}).get("session", "")
    return {
        "anchored": result["anchored"],
        "session_reset": result.get("session"),
        "weekly_reset": result.get("weekly"),
        "session_idle": any(p in session_block.lower() for p in _SESSION_IDLE_PATTERNS),
        "blocks": result.get("blocks", {}),
    }


def codex_reset_sections(text: str) -> dict[str, Any]:
    """按 Codex 实际额度标题提取窗口块，避免把说明文字误认成额度标题。"""
    positions: list[tuple[str, int]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        key = _CODEX_USAGE_LABELS.get(line.strip().lower())
        if key:
            positions.append((key, offset))
        offset += len(line)

    blocks: dict[str, str] = {}
    for index, (key, start) in enumerate(positions):
        end = positions[index + 1][1] if index + 1 < len(positions) else len(text)
        blocks[key] = text[start:end]

    resets: dict[str, Any] = {"anchored": bool(positions), "blocks": blocks}
    for key in ("five_hour", "weekly", "monthly"):
        block = blocks.get(key, "")
        match = _RESET_LINE.search(block)
        resets[key] = match.group(1).strip().rstrip(".") if match else None
    return {
        "anchored": resets["anchored"],
        "five_hour_reset": resets["five_hour"],
        "weekly_reset": resets["weekly"],
        "monthly_reset": resets["monthly"],
        "blocks": blocks,
    }


def _extract_reset_text(block: str) -> str | None:
    """从单个额度块中提取英文或中文重置时间文案。"""
    match = _CN_RESET_LINE.search(block)
    if match:
        return match.group(1).strip().rstrip("。.")
    match = _RESET_LINE.search(block)
    if match:
        return match.group(1).strip().rstrip("。.")
    return None


def gemini_reset_sections(text: str) -> dict[str, Any]:
    """按 Gemini 额度页小节标题（中/英）切分当前用量与每周限额块。"""
    lowered = text.lower()
    positions: list[tuple[str, int, int]] = []
    cursor = 0
    for key, markers in GEMINI_SECTIONS:
        best_idx = -1
        best_len = 0
        for marker in markers:
            idx = lowered.find(marker.lower(), cursor)
            if idx >= 0 and (best_idx < 0 or idx < best_idx):
                best_idx = idx
                best_len = len(marker)
        if best_idx < 0:
            continue
        positions.append((key, best_idx, best_len))
        cursor = best_idx + best_len

    blocks: dict[str, str] = {}
    ends = [index for _, index, _ in positions[1:]] + [len(text)]
    for (key, start, _), end in zip(positions, ends):
        if key:
            blocks[key] = text[start:end]

    return {
        "anchored": bool(blocks),
        "session_reset": _extract_reset_text(blocks["session"]) if "session" in blocks else None,
        "weekly_reset": _extract_reset_text(blocks["weekly"]) if "weekly" in blocks else None,
        "blocks": blocks,
    }


_AGY_GROUP_MARKERS = (
    ("gemini", ("gemini models",)),
    ("third_party", ("claude and gpt models", "third-party models", "partner models")),
    ("", ("usage settings loaded", "ai credits", "model credits")),
)
_AGY_BUCKET_MARKERS = (
    ("weekly", ("weekly limit remaining", "weekly limit")),
    ("five_hour", ("five hour limit remaining", "5-hour limit remaining", "5 hour limit remaining", "five hour limit", "5-hour limit")),
)


def _extract_agy_group_buckets(group_text: str) -> dict[str, dict[str, str | None]]:
    """从 Antigravity 单个模型组文本块中提取 weekly 与 five_hour 剩余百分比及刷新时间。"""
    lowered = group_text.lower()
    positions: list[tuple[str, int, int]] = []
    for key, markers in _AGY_BUCKET_MARKERS:
        best_idx = -1
        best_len = 0
        for marker in markers:
            idx = lowered.find(marker)
            if idx >= 0 and (best_idx < 0 or idx < best_idx):
                best_idx = idx
                best_len = len(marker)
        if best_idx >= 0:
            positions.append((key, best_idx, best_len))
    positions.sort(key=lambda item: item[1])

    out: dict[str, dict[str, str | None]] = {}
    ends = [pos[1] for pos in positions[1:]] + [len(group_text)]
    for (key, start, _), end in zip(positions, ends):
        block = group_text[start:end]
        pct_match = re.search(r"(\d+(?:\.\d+)?\s*%)", block)
        refresh_match = _REFRESH_LINE.search(block) or _RESET_LINE.search(block)
        out[key] = {
            "remaining": pct_match.group(1).strip() if pct_match else None,
            "reset_at": refresh_match.group(1).strip().rstrip("。.") if refresh_match else None,
        }
    return out


def agy_quota_sections(text: str) -> dict[str, Any]:
    """解析 Antigravity Web Settings > Usage 页面的 Gemini Models 与 Claude & GPT models 额度。"""
    lowered = text.lower()
    positions: list[tuple[str, int, int]] = []
    cursor = 0
    for key, markers in _AGY_GROUP_MARKERS:
        best_idx = -1
        best_len = 0
        for marker in markers:
            idx = lowered.find(marker, cursor)
            if idx >= 0 and (best_idx < 0 or idx < best_idx):
                best_idx = idx
                best_len = len(marker)
        if best_idx < 0:
            continue
        positions.append((key, best_idx, best_len))
        cursor = best_idx + best_len

    blocks: dict[str, str] = {}
    ends = [pos[1] for pos in positions[1:]] + [len(text)]
    for (key, start, _), end in zip(positions, ends):
        if key:
            blocks[key] = text[start:end]

    plan_match = re.search(r"your\s+plan\s*:\s*([^\n]{1,60})", text, flags=re.I)
    return {
        "anchored": bool(blocks),
        "plan": plan_match.group(1).strip() if plan_match else None,
        "gemini": _extract_agy_group_buckets(blocks["gemini"]) if "gemini" in blocks else {},
        "third_party": _extract_agy_group_buckets(blocks["third_party"]) if "third_party" in blocks else {},
        "blocks": blocks,
    }


_RELATIVE_UNITS = (
    (re.compile(r"(\d+)\s*(?:d(?:ays?)?\b|天)", re.I), "days"),
    (re.compile(r"(\d+)\s*(?:h(?:r|rs|our|ours)?\b|小时)", re.I), "hours"),
    (re.compile(r"(\d+)\s*(?:m(?:in|ins|inute|inutes)?\b|分钟)", re.I), "minutes"),
)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_ABSOLUTE_FORMATS = (
    "%b %d, %Y, %I:%M %p",
    "%b %d, %Y %I:%M %p",
    "%b %d, %Y at %I:%M %p",
    "%b %d, %Y %H:%M",
    "%b %d, %Y at %H:%M",
    "%B %d, %Y, %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%B %d, %Y at %I:%M %p",
    "%B %d, %Y %H:%M",
    "%B %d, %Y at %H:%M",
    "%b %d, %Y",
)
_ABSOLUTE_NO_YEAR_FORMATS = (
    "%b %d, %I:%M %p",
    "%b %d %I:%M %p",
    "%b %d at %I:%M %p",
    "%B %d, %I:%M %p",
    "%B %d %I:%M %p",
    "%B %d at %I:%M %p",
    "%b %d, %H:%M",
    "%b %d %H:%M",
    "%b %d at %H:%M",
    "%B %d, %H:%M",
    "%B %d %H:%M",
    "%B %d at %H:%M",
)


def _apply_cn_meridiem(hour: int, period: str | None) -> int:
    if not period:
        return hour
    if period in ("下午", "晚上") and hour < 12:
        return hour + 12
    if period == "中午" and 1 <= hour <= 11:
        return hour + 12
    if period in ("凌晨", "上午", "早上") and hour == 12:
        return 0
    return hour


def _parse_clock(value: str) -> tuple[int, int] | None:
    match = re.match(
        r"(?:(凌晨|上午|早上|中午|下午|晚上)\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        value.strip(),
        flags=re.I,
    )
    if not match:
        return None
    cn_period, raw_hour, raw_minute, raw_meridiem = match.groups()
    hour, minute = int(raw_hour), int(raw_minute or 0)
    meridiem = (raw_meridiem or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    else:
        hour = _apply_cn_meridiem(hour, cn_period)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _parse_clock_exact(value: str) -> tuple[int, int] | None:
    """整串就是一个时钟时间时才返回；"Oct 1" 这类必须落空，否则会被当成 1 点。

    支持：
    - 英文 12 小时制（如 "3:59 AM"、"5 PM"）
    - 24 小时带冒号时刻（如 "5:17"、"15:17"，Gemini 中文页面使用此格式）
    - 中文时段 + 时刻（如 "上午5:17"、"下午3:17"）
    """
    text = value.strip()
    if re.fullmatch(r"\d{1,2}(?::\d{2})?\s*(?:am|pm)", text, flags=re.I):
        return _parse_clock(text)
    if re.fullmatch(r"(?:(?:凌晨|上午|早上|中午|下午|晚上)\s*)?\d{1,2}:\d{2}", text):
        return _parse_clock(text)
    return None


def _parse_cn_datetime(cleaned: str, now: datetime) -> datetime | None:
    """解析中文日期时间（如 "1月7日15:17"、"2027年1月7日 下午3:17"、"明天 5:17"）。"""
    rel_day = re.fullmatch(
        r"(今天|今日|明天|明日)\s*(?:(凌晨|上午|早上|中午|下午|晚上)\s*)?(\d{1,2}):(\d{2})",
        cleaned,
    )
    if rel_day:
        day_word, cn_period, raw_hour, raw_minute = rel_day.groups()
        hour = _apply_cn_meridiem(int(raw_hour), cn_period)
        minute = int(raw_minute)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        base = now + (timedelta(days=1) if day_word in ("明天", "明日") else timedelta())
        return base.replace(hour=hour, minute=minute, second=0, microsecond=0)

    match = re.fullmatch(
        r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]\s*"
        r"(?:(?:(凌晨|上午|早上|中午|下午|晚上)\s*)?(\d{1,2}):(\d{2})\s*(am|pm)?)?",
        cleaned,
        flags=re.I,
    )
    if not match:
        return None
    raw_year, raw_month, raw_day, cn_period, raw_hour, raw_minute, raw_meridiem = match.groups()
    month, day = int(raw_month), int(raw_day)
    if raw_hour is not None:
        hour, minute = int(raw_hour), int(raw_minute or 0)
        meridiem = (raw_meridiem or "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        else:
            hour = _apply_cn_meridiem(hour, cn_period)
    else:
        hour, minute = 0, 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    if raw_year:
        try:
            return datetime(int(raw_year), month, day, hour, minute, tzinfo=now.tzinfo)
        except ValueError:
            return None

    for year in (now.year, now.year + 1):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=now.tzinfo)
        except ValueError:
            continue
        if candidate >= now:
            return candidate
    return None


def normalize_reset(raw: Any, now: datetime) -> datetime | None:
    """把页面上的重置文案换算成带时区的绝对时间。

    页面按**浏览器所在时区**渲染，采集容器跑在 UTC，而 console 和飞书卡片在 CST 里读——
    裸字符串每往下游传一层就再猜一次时区，"Sep 7, 2026 2:24 AM" 因此在看板上被当成 CST，
    整整早了 8 小时，显示成「已过期」（2026-09-07 实测）。归一化只在采集侧做一次。

    ``now`` 必须带 tzinfo（容器本地时区），返回值沿用同一时区；认不出来返回 ``None``，
    由调用方保留原始字符串，不猜。
    """
    if not raw:
        return None
    value = str(raw).strip()
    if not value:
        return None
    delta: dict[str, int] = {}
    for pattern, unit in _RELATIVE_UNITS:
        match = pattern.search(value)
        if match:
            delta[unit] = int(match.group(1))
    if delta:
        return now + timedelta(**delta)
    cleaned = value.rstrip(".。")
    cn_parsed = _parse_cn_datetime(cleaned, now)
    if cn_parsed is not None:
        return cn_parsed
    for fmt in _ABSOLUTE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=now.tzinfo)
        except ValueError:
            continue
    for fmt in _ABSOLUTE_NO_YEAR_FORMATS:
        try:
            parsed = datetime.strptime(f"{cleaned} {now.year}", f"{fmt} %Y").replace(tzinfo=now.tzinfo)
            return parsed if parsed >= now else parsed.replace(year=now.year + 1)
        except ValueError:
            continue
    weekday_match = re.match(r"(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s+(?:at\s+)?(.+)$", cleaned, flags=re.I)
    if weekday_match:
        prefix = weekday_match.group(1).lower()
        target = next(index for index, name in enumerate(_WEEKDAYS) if name.startswith(prefix))
        clock = _parse_clock(weekday_match.group(2))
        if clock is None:
            return None
        candidate = now.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        ahead = (target - now.weekday()) % 7
        if ahead == 0 and candidate <= now:
            ahead = 7
        return candidate + timedelta(days=ahead)
    # ⚠️ 2026-09-07 生产实测：5 小时窗口用掉一部分后，页面把重置时间渲染成裸时钟
    # （"Resets 3:59 AM"），既没有日期也没有星期。认不出来就没有 iso，看板会退回原文
    # 且不显示倒计时——这一格因此看着像坏了。按「下一次出现该时刻」解析。
    clock_only = _parse_clock_exact(cleaned)
    if clock_only is not None:
        candidate = now.replace(hour=clock_only[0], minute=clock_only[1], second=0, microsecond=0)
        return candidate if candidate > now else candidate + timedelta(days=1)
    month_day = re.match(r"([A-Za-z]{3,9})\s+(\d{1,2})$", cleaned)
    if month_day:
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                parsed = datetime.strptime(
                    f"{month_day.group(1)} {month_day.group(2)} {now.year}", fmt
                ).replace(tzinfo=now.tzinfo)
            except ValueError:
                continue
            return parsed if parsed >= now else parsed.replace(year=now.year + 1)
    return None


def countdown_label(minutes: int) -> str:
    """倒计时文案，英文单位：``6d 21h`` / ``3h 47min`` / ``47min``。

    分钟一律写 ``min`` 不写 ``m``——单个 m 在时间语境里会被读成 month。卡片一格只有半屏
    宽，中文单位（「6天21小时」）比英文长一半，容易把这一行挤到折行。
    """
    days, hours, mins = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {mins}min" if mins else f"{hours}h"
    return f"{mins}min"


def pick_report_slot(now: datetime, slots: list[str]) -> str | None:
    """选出 ``now`` 所在这一天已经走过的最后一档报表时刻。

    ⚠️ ``now`` 必须带**展示时区**。容器跑在 UTC，按容器本地时间判会让 08:00/13:00/20:00
    三档落到 16:00/21:00/04:00 (SGT)——2026-09-06 那条「早报」是次日 04:21 才到的。
    """
    slot = None
    for item in slots:
        try:
            hour, minute = (int(value) for value in item.split(":", 1))
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (TypeError, ValueError):
            continue
        if now >= candidate:
            slot = item
    return slot


def event_key(provider: str, fields: dict[str, Any]) -> str:
    marker = (fields.get("weekly_reset_at") or fields.get("reset_at") or
              fields.get("weekly_remaining") or fields.get("remaining") or "unknown")
    window = fields.get("weekly_window") or fields.get("window", "")
    return f"{provider}:{window}:{marker}"


def record_event_once(conn: sqlite3.Connection, key: str, provider: str, detected_at: str,
                      payload: dict[str, Any]) -> bool:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS quota_events (event_key TEXT PRIMARY KEY, provider TEXT NOT NULL, detected_at TEXT NOT NULL, payload_json TEXT NOT NULL)"
    )
    cursor = conn.execute(
        "INSERT OR IGNORE INTO quota_events(event_key,provider,detected_at,payload_json) VALUES(?,?,?,?)",
        (key, provider, detected_at, json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    return cursor.rowcount == 1


def get_meta(conn: sqlite3.Connection, key: str) -> str:
    """读一条跨重启的小状态。表不存在时返回空串，不抛。"""
    conn.execute("CREATE TABLE IF NOT EXISTS quota_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM quota_meta WHERE key=?", (key,)).fetchone()
    return "" if row is None else str(row[0])


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """写一条跨重启的小状态。

    ⚠️ 日报的「本日已发到哪一档」必须落库，不能只放在进程内。放在模块级变量里时，
    容器每重启一次就会把当天最近一档重发一遍——2026-09-07 一天之内因为连续换镜像，
    同一档日报补发了好几次。
    """
    conn.execute("CREATE TABLE IF NOT EXISTS quota_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO quota_meta(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()


def screenshot_url(capture_id: int, *, prefix: str = "/v1/quota/captures") -> str:
    """Return a same-origin URL; callers should expose it behind Authelia."""
    return f"{prefix}/{int(capture_id)}/screenshot"


# ---- X（推文）观察位 --------------------------------------------------------

_STATUS_ID = re.compile(r"/status/(\d+)")


def post_id(url: Any) -> str:
    """从帖子永久链接里取出 status id。

    取 id 而不是整条 URL 当去重键：同一条帖子的链接会带 ``/photo/1``、``/analytics``
    等后缀，按整条 URL 去重会把同一条帖子重复推送。认不出来返回空串，调用方跳过——
    宁可漏推一条，也不要用不稳定的键去重。
    """
    match = _STATUS_ID.search(str(url or ""))
    return match.group(1) if match else ""


def is_reset_post(text: Any, keywords: tuple[str, ...]) -> bool:
    """帖子正文是否命中重置相关关键词（大小写不敏感）。"""
    lowered = str(text or "").lower()
    return any(word in lowered for word in keywords)


def post_is_fresh(posted_at: Any, now: datetime, max_age_hours: float) -> bool:
    """帖子是否落在告警窗口内。

    ⚠️ 首次上线时时间线上全是旧帖，缺这道闸门会一次性推出一串历史告警。时间取
    ``<time datetime>`` 的 ISO 值（X 给的是 UTC），认不出来当作**不新鲜**：宁可漏推。
    """
    raw = str(posted_at or "").strip()
    if not raw:
        return False
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=now.tzinfo)
    age_hours = (now - moment).total_seconds() / 3600.0
    return -1.0 <= age_hours <= max_age_hours


def alertable_posts(posts: list[dict[str, Any]], now: datetime, *,
                    keywords: tuple[str, ...], max_age_hours: float) -> list[dict[str, Any]]:
    """挑出「新鲜 + 命中关键词 + 有稳定 id」的帖子，按时间从旧到新。

    顺序是从旧到新，多条一起出现时通知的先后跟发帖顺序一致。
    """
    picked = [
        post for post in posts
        if post_id(post.get("url"))
        and is_reset_post(post.get("text"), keywords)
        and post_is_fresh(post.get("posted_at"), now, max_age_hours)
    ]
    return sorted(picked, key=lambda item: str(item.get("posted_at") or ""))


# ---- 多账号与浏览器配置解析 --------------------------------------------------

def parse_bool_flag(raw: Any, default: bool = True) -> bool:
    """解析常见布尔环境变量或配置值。"""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def env_flag(name: str, default: bool = True) -> bool:
    """读取布尔环境变量。"""
    return parse_bool_flag(os.getenv(name), default)


def parse_csv_set(raw: str | None) -> set[str]:
    """解析逗号分隔的字符串集合。"""
    return {item.strip() for item in str(raw or "").split(",") if item.strip()}


def normalize_x_handle(raw: str | None) -> str:
    """将 X 用户名或个人主页 URL 归一化为纯 handle（不含 @）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = re.match(r"^https?://(?:www\.)?(?:x|twitter)\.com/([^/?#]+)", text, flags=re.I)
    if match:
        text = match.group(1)
    return text.strip().lstrip("@")


def parse_x_accounts(raw: str | None) -> list[str]:
    """解析逗号分隔的多个 X 观察位账号，按出现顺序去重。"""
    seen: set[str] = set()
    handles: list[str] = []
    for entry in str(raw or "").split(","):
        handle = normalize_x_handle(entry)
        if not handle:
            continue
        key = handle.lower()
        if key in seen:
            continue
        seen.add(key)
        handles.append(handle)
    return handles


def make_x_target(
    handle: str,
    *,
    port: int = 9224,
    name: str = "",
    is_custom: bool = False,
) -> dict[str, Any]:
    """构造 X 观察位目标字典。"""
    clean = normalize_x_handle(handle)
    target: dict[str, Any] = {
        "id": f"x-{clean}",
        "kind": "x",
        "account": clean,
        "name": name.strip() or f"@{clean}",
        "cdp_port": int(port or 9224),
        "cdp_url": f"http://127.0.0.1:{int(port or 9224)}",
        "url": f"https://x.com/{clean}",
        "icon": "📣",
        "color": "wathet",
        "tag_color": "orange",
    }
    if is_custom:
        target["is_custom"] = True
    return target


def load_control_state(path: Path) -> dict[str, Any]:
    """读取持久化的运行时开关与动态目标状态（targets / browsers / extra_targets）。"""
    empty: dict[str, Any] = {"targets": {}, "browsers": {}, "extra_targets": []}
    if not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    result: dict[str, Any] = {"targets": {}, "browsers": {}, "extra_targets": []}
    for section in ("targets", "browsers"):
        raw_sec = data.get(section)
        if isinstance(raw_sec, dict):
            for k, v in raw_sec.items():
                key = str(k).strip()
                if key and isinstance(v, bool):
                    result[section][key] = v
    raw_extra = data.get("extra_targets")
    if isinstance(raw_extra, list):
        for item in raw_extra:
            if isinstance(item, dict) and item.get("id"):
                result["extra_targets"].append(dict(item))
    return result


def save_control_state(path: Path, state: dict[str, Any]) -> None:
    """原子写入运行时开关与动态目标状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    extra_targets = [
        dict(item)
        for item in (state.get("extra_targets") or [])
        if isinstance(item, dict) and item.get("id")
    ]
    normalized: dict[str, Any] = {
        "targets": {str(k): bool(v) for k, v in (state.get("targets") or {}).items()},
        "browsers": {str(k): bool(v) for k, v in (state.get("browsers") or {}).items()},
    }
    if extra_targets:
        normalized["extra_targets"] = extra_targets
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _apply_target_states(
    targets: list[dict[str, Any]],
    *,
    include_codex: bool = True,
    include_claude: bool = True,
    include_gemini: bool = True,
    include_agy: bool = True,
    include_x: bool = True,
    disabled_targets: Iterable[str] | None = None,
    target_overrides: dict[str, bool] | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    disabled_set = {str(x).strip() for x in (disabled_targets or ()) if str(x).strip()}
    overrides = {str(k).strip(): bool(v) for k, v in (target_overrides or {}).items()}
    kind_defaults = {
        "codex": include_codex,
        "claude": include_claude,
        "gemini": include_gemini,
        "agy": include_agy,
        "x": include_x,
    }
    final: list[dict[str, Any]] = []
    for item in targets:
        acc = dict(item)
        acc_id = str(acc["id"])
        kind = str(acc.get("kind") or provider_kind(acc_id))
        base_enabled = parse_bool_flag(acc.get("enabled"), True)
        kind_enabled = kind_defaults.get(kind, True)
        config_enabled = base_enabled and kind_enabled and (acc_id not in disabled_set)
        has_override = acc_id in overrides
        enabled = overrides[acc_id] if has_override else config_enabled
        acc["config_enabled"] = config_enabled
        acc["has_override"] = has_override
        acc["enabled"] = enabled
        if include_disabled or enabled:
            final.append(acc)
    return final

def provider_kind(provider: str) -> str:
    """归一化 provider 标识为基础平台类型 ('codex', 'claude', 'gemini', 或 'x')。"""
    lowered = str(provider or "").lower().strip()
    if lowered.startswith("x-") or lowered.startswith("x:") or lowered == "x":
        return "x"
    for base in ("codex", "claude", "gemini", "agy"):
        if lowered == base or lowered.startswith(f"{base}_") or lowered.startswith(f"{base}-") or lowered.startswith(f"{base}:"):
            return base
    return lowered


def _clean_prefixed_label(raw: str, prefix: str) -> str:
    name = str(raw or "").strip()
    if not name:
        return prefix
    match = re.search(rf"{re.escape(prefix)}\s*\(([^)]+)\)", name, flags=re.I)
    if match:
        inner = match.group(1).strip()
        if "@" in inner:
            inner = inner.split("@")[0].strip()
        return f"{prefix} ({inner})"
    if "@" in name:
        name = name.split("@")[0].strip()
    if name.lower() == prefix.lower():
        return prefix
    return f"{prefix} ({name})"


def clean_account_label(raw: str) -> str:
    """从配置提取展示名称，截取用户名或邮箱前缀，格式化为 Codex (<name>)。"""
    return _clean_prefixed_label(raw, "Codex")


def clean_gemini_label(raw: str) -> str:
    """从配置提取 Gemini 展示名称，格式化为 Gemini (<name>)。"""
    return _clean_prefixed_label(raw, "Gemini")


def clean_agy_label(raw: str) -> str:
    """从配置提取 Antigravity 展示名称，格式化为 Antigravity (<name>)。"""
    return _clean_prefixed_label(raw, "Antigravity")


AGY_USAGE_URL = "https://antigravity.google.com/remote?settingsOpen=true&settingsScreen=Usage"


def parse_agy_account_entry(entry: Any, default_port: int = 9224, index: int = 0) -> dict[str, Any]:
    """解析单个 Antigravity 账号配置（支持字典或字符串）。"""
    if isinstance(entry, dict):
        raw_id = str(entry.get("id") or ("agy" if index == 0 else f"agy_{entry.get('port', default_port)}")).strip()
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "agy"
        port = int(entry.get("port") or entry.get("cdp_port") or default_port)
        name = clean_agy_label(entry.get("name") or account_id)
        url = str(entry.get("url") or AGY_USAGE_URL).strip()
        row: dict[str, Any] = {
            "id": account_id,
            "kind": "agy",
            "name": name,
            "cdp_port": port,
            "cdp_url": f"http://127.0.0.1:{port}",
            "url": url,
            "icon": "∩",
            "color": "green",
            "tag_color": "green",
        }
        if entry.get("group"):
            row["group"] = str(entry["group"]).strip()
        return row

    text = str(entry or "").strip()
    if not text:
        return {}
    parts = [p.strip() for p in text.split(":") if p.strip()]
    if len(parts) == 1:
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "_", parts[0].split("@")[0].strip()).strip("_")
        account_id = "agy" if index == 0 else f"agy_{clean_user or default_port}"
        name = clean_agy_label(parts[0])
        port = default_port
    elif len(parts) == 2:
        if parts[0].isdigit():
            port = int(parts[0])
            label_part = parts[1]
        elif parts[1].isdigit():
            label_part = parts[0]
            port = int(parts[1])
        else:
            label_part = parts[0]
            port = default_port
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "_", label_part.split("@")[0].strip()).strip("_")
        account_id = "agy" if index == 0 else f"agy_{clean_user or port}"
        name = clean_agy_label(label_part)
    else:
        raw_id = parts[0]
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "agy"
        port = int(parts[1]) if parts[1].isdigit() else default_port
        raw_name = ":".join(parts[2:])
        name = clean_agy_label(raw_name)

    return {
        "id": account_id,
        "kind": "agy",
        "name": name,
        "cdp_port": port,
        "cdp_url": f"http://127.0.0.1:{port}",
        "url": AGY_USAGE_URL,
        "icon": "∩",
        "color": "green",
        "tag_color": "green",
    }


def parse_gemini_account_entry(entry: Any, default_port: int = 9224, index: int = 0) -> dict[str, Any]:
    """解析单个 Gemini 账号配置（支持字典或字符串，格式同 QUOTA_CODEX_ACCOUNTS）。"""
    if isinstance(entry, dict):
        raw_id = str(entry.get("id") or ("gemini" if index == 0 else f"gemini_{entry.get('port', default_port)}")).strip()
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "gemini"
        port = int(entry.get("port") or entry.get("cdp_port") or default_port)
        name = clean_gemini_label(entry.get("name") or account_id)
        url = str(entry.get("url") or "https://gemini.google.com/usage").strip()
        return {
            "id": account_id,
            "kind": "gemini",
            "name": name,
            "cdp_port": port,
            "cdp_url": f"http://127.0.0.1:{port}",
            "url": url,
            "icon": "✦",
            "color": "purple",
            "tag_color": "purple",
        }

    text = str(entry or "").strip()
    if not text:
        return {}
    parts = [p.strip() for p in text.split(":") if p.strip()]
    if len(parts) == 1:
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "_", parts[0].split("@")[0].strip()).strip("_")
        account_id = "gemini" if index == 0 else f"gemini_{clean_user or default_port}"
        name = clean_gemini_label(parts[0])
        port = default_port
    elif len(parts) == 2:
        if parts[0].isdigit():
            port = int(parts[0])
            label_part = parts[1]
        elif parts[1].isdigit():
            label_part = parts[0]
            port = int(parts[1])
        else:
            label_part = parts[0]
            port = default_port
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "_", label_part.split("@")[0]).strip("_")
        account_id = "gemini" if index == 0 else f"gemini_{clean_user or port}"
        name = clean_gemini_label(label_part)
    else:
        raw_id = parts[0]
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "gemini"
        port = int(parts[1]) if parts[1].isdigit() else default_port
        raw_name = ":".join(parts[2:])
        name = clean_gemini_label(raw_name)

    return {
        "id": account_id,
        "kind": "gemini",
        "name": name,
        "cdp_port": port,
        "cdp_url": f"http://127.0.0.1:{port}",
        "url": "https://gemini.google.com/usage",
        "icon": "✦",
        "color": "purple",
        "tag_color": "purple",
    }


def parse_codex_account_entry(entry: Any, default_port: int = 9224, index: int = 0) -> dict[str, Any]:
    """解析单个 Codex 账号配置（支持字典或字符串）。"""
    if isinstance(entry, dict):
        raw_id = str(entry.get("id") or ("codex" if index == 0 else f"codex_{entry.get('port', default_port)}")).strip()
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "codex"
        port = int(entry.get("port") or entry.get("cdp_port") or default_port)
        name = clean_account_label(entry.get("name") or account_id)
        url = str(entry.get("url") or "https://chatgpt.com/codex/cloud/settings/usage").strip()
        return {
            "id": account_id,
            "kind": "codex",
            "name": name,
            "cdp_port": port,
            "cdp_url": f"http://127.0.0.1:{port}",
            "url": url,
            "icon": "֎",
            "color": "blue",
            "tag_color": "blue",
        }

    text = str(entry or "").strip()
    if not text:
        return {}
    parts = [p.strip() for p in text.split(":") if p.strip()]
    if len(parts) == 1:
        clean_user = parts[0].split("@")[0].strip()
        account_id = "codex" if index == 0 else f"codex_{clean_user}"
        name = clean_account_label(parts[0])
        port = default_port
    elif len(parts) == 2:
        if parts[0].isdigit():
            port = int(parts[0])
            label_part = parts[1]
        elif parts[1].isdigit():
            label_part = parts[0]
            port = int(parts[1])
        else:
            label_part = parts[0]
            port = default_port
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "_", label_part.split("@")[0]).strip("_")
        account_id = "codex" if (index == 0 and port == 9224) else f"codex_{clean_user or port}"
        name = clean_account_label(label_part)
    else:
        raw_id = parts[0]
        account_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.split("@")[0]).strip("_") or "codex"
        port = int(parts[1]) if parts[1].isdigit() else default_port
        raw_name = ":".join(parts[2:])
        name = clean_account_label(raw_name)

    return {
        "id": account_id,
        "kind": "codex",
        "name": name,
        "cdp_port": port,
        "cdp_url": f"http://127.0.0.1:{port}",
        "url": "https://chatgpt.com/codex/cloud/settings/usage",
        "icon": "֎",
        "color": "blue",
        "tag_color": "blue",
    }


def _merge_extra_targets(
    base: list[dict[str, Any]],
    extra_targets: Iterable[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    merged = list(base)
    seen_ids = {str(item["id"]).lower() for item in merged}
    for raw in extra_targets or ():
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or provider_kind(str(raw.get("id") or ""))).strip()
        if kind == "x":
            handle = normalize_x_handle(raw.get("account") or str(raw.get("id") or "").removeprefix("x-"))
            if not handle:
                continue
            item = make_x_target(
                handle,
                port=int(raw.get("cdp_port") or raw.get("port") or 9224),
                name=str(raw.get("name") or ""),
                is_custom=True,
            )
        elif kind == "agy":
            acc_id = str(raw.get("id") or "").strip()
            if not acc_id:
                continue
            port = int(raw.get("cdp_port") or raw.get("port") or 9224)
            item = {
                "id": acc_id,
                "kind": "agy",
                "name": str(raw.get("name") or clean_agy_label(acc_id)),
                "cdp_port": port,
                "cdp_url": f"http://127.0.0.1:{port}",
                "url": str(raw.get("url") or AGY_USAGE_URL),
                "icon": str(raw.get("icon") or "∩"),
                "color": str(raw.get("color") or "green"),
                "tag_color": str(raw.get("tag_color") or "green"),
                "is_custom": True,
            }
            if raw.get("group"):
                item["group"] = str(raw["group"]).strip()
        elif kind == "gemini":
            acc_id = str(raw.get("id") or "").strip()
            if not acc_id:
                continue
            port = int(raw.get("cdp_port") or raw.get("port") or 9224)
            item = {
                "id": acc_id,
                "kind": "gemini",
                "name": str(raw.get("name") or clean_gemini_label(acc_id)),
                "cdp_port": port,
                "cdp_url": f"http://127.0.0.1:{port}",
                "url": str(raw.get("url") or "https://gemini.google.com/usage"),
                "icon": str(raw.get("icon") or "✦"),
                "color": str(raw.get("color") or "purple"),
                "tag_color": str(raw.get("tag_color") or "purple"),
                "is_custom": True,
            }
        else:
            acc_id = str(raw.get("id") or "").strip()
            if not acc_id:
                continue
            port = int(raw.get("cdp_port") or raw.get("port") or 9224)
            item = {
                "id": acc_id,
                "kind": kind,
                "name": str(raw.get("name") or acc_id),
                "cdp_port": port,
                "cdp_url": f"http://127.0.0.1:{port}",
                "url": str(raw.get("url") or ""),
                "icon": str(raw.get("icon") or "•"),
                "color": str(raw.get("color") or "grey"),
                "tag_color": str(raw.get("tag_color") or "grey"),
                "is_custom": True,
            }
        if item["id"].lower() in seen_ids:
            continue
        seen_ids.add(item["id"].lower())
        merged.append(item)
    return merged


def resolve_accounts(
    raw_accounts: str | None = None,
    raw_codex_accounts: str | None = None,
    x_account: str | None = None,
    include_claude: bool = True,
    *,
    raw_gemini_accounts: str | None = None,
    raw_agy_accounts: str | None = None,
    include_codex: bool = True,
    include_gemini: bool = True,
    include_agy: bool = True,
    include_x: bool = True,
    disabled_targets: Iterable[str] | None = None,
    target_overrides: dict[str, bool] | None = None,
    extra_targets: Iterable[dict[str, Any]] | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    """解析完整的采集目标账号列表，保持对单账号部署的 100% 向后兼容。"""
    if raw_accounts and raw_accounts.strip():
        text = raw_accounts.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    results: list[dict[str, Any]] = []
                    for i, item in enumerate(parsed):
                        if not isinstance(item, dict):
                            continue
                        acc_id = str(item.get("id") or f"target_{i+1}")
                        kind = str(item.get("kind") or provider_kind(acc_id))
                        port = int(item.get("port") or item.get("cdp_port") or 9224)
                        name = str(item.get("name") or acc_id)
                        icon = str(item.get("icon") or (
                            "֎" if kind == "codex" else (
                                "✴️" if kind == "claude" else (
                                    "✦" if kind == "gemini" else (
                                        "∩" if kind == "agy" else ("📣" if kind == "x" else "•")
                                    )
                                )
                            )
                        ))
                        color = str(item.get("color") or (
                            "blue" if kind == "codex" else (
                                "orange" if kind == "claude" else (
                                    "purple" if kind == "gemini" else (
                                        "green" if kind == "agy" else ("wathet" if kind == "x" else "grey")
                                    )
                                )
                            )
                        ))
                        tag_color = str(item.get("tag_color") or ("orange" if kind == "x" else color))
                        account_handle = ""
                        if kind == "x":
                            account_handle = normalize_x_handle(
                                item.get("account") or item.get("url") or (acc_id[2:] if acc_id.lower().startswith("x-") else "")
                            )
                        url = str(item.get("url") or (
                            "https://chatgpt.com/codex/cloud/settings/usage" if kind == "codex" else (
                                "https://claude.ai/settings/usage" if kind == "claude" else (
                                    "https://gemini.google.com/usage" if kind == "gemini" else (
                                        AGY_USAGE_URL if kind == "agy" else (
                                            f"https://x.com/{account_handle}" if kind == "x" and account_handle else ""
                                        )
                                    )
                                )
                            )
                        ))
                        row: dict[str, Any] = {
                            "id": acc_id,
                            "kind": kind,
                            "name": name,
                            "cdp_port": port,
                            "cdp_url": f"http://127.0.0.1:{port}",
                            "url": url,
                            "icon": icon,
                            "color": color,
                            "tag_color": tag_color,
                            "enabled": parse_bool_flag(item.get("enabled"), True),
                        }
                        if item.get("group"):
                            row["group"] = str(item["group"]).strip()
                        if account_handle:
                            row["account"] = account_handle
                        results.append(row)
                    if results:
                        results = _merge_extra_targets(results, extra_targets)
                        return _apply_target_states(
                            results,
                            include_codex=include_codex,
                            include_claude=include_claude,
                            include_gemini=include_gemini,
                            include_agy=include_agy,
                            include_x=include_x,
                            disabled_targets=disabled_targets,
                            target_overrides=target_overrides,
                            include_disabled=include_disabled,
                        )
            except json.JSONDecodeError:
                pass

    codex_targets: list[dict[str, Any]] = []
    if raw_codex_accounts and raw_codex_accounts.strip():
        text = raw_codex_accounts.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    for i, item in enumerate(parsed):
                        target = parse_codex_account_entry(item, 9224 + i, i)
                        if target:
                            codex_targets.append(target)
            except json.JSONDecodeError:
                pass
        if not codex_targets:
            entries = [e.strip() for e in text.split(",") if e.strip()]
            for i, entry in enumerate(entries):
                target = parse_codex_account_entry(entry, 9224 + i, i)
                if target:
                    codex_targets.append(target)

    if not codex_targets:
        codex_targets = [{
            "id": "codex",
            "kind": "codex",
            "name": "Codex",
            "cdp_port": 9224,
            "cdp_url": "http://127.0.0.1:9224",
            "url": "https://chatgpt.com/codex/cloud/settings/usage",
            "icon": "֎",
            "color": "blue",
            "tag_color": "blue",
        }]

    results = list(codex_targets)

    gemini_targets: list[dict[str, Any]] = []
    if raw_gemini_accounts and raw_gemini_accounts.strip():
        text = raw_gemini_accounts.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    for i, item in enumerate(parsed):
                        target = parse_gemini_account_entry(item, 9224 + i, i)
                        if target:
                            gemini_targets.append(target)
            except json.JSONDecodeError:
                pass
        if not gemini_targets:
            entries = [e.strip() for e in text.split(",") if e.strip()]
            for i, entry in enumerate(entries):
                target = parse_gemini_account_entry(entry, 9224 + i, i)
                if target:
                    gemini_targets.append(target)
    agy_targets: list[dict[str, Any]] = []
    if raw_agy_accounts and raw_agy_accounts.strip():
        text = raw_agy_accounts.strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    for i, item in enumerate(parsed):
                        target = parse_agy_account_entry(item, 9224 + i, i)
                        if target:
                            agy_targets.append(target)
            except json.JSONDecodeError:
                pass
        if not agy_targets:
            entries = [e.strip() for e in text.split(",") if e.strip()]
            for i, entry in enumerate(entries):
                target = parse_agy_account_entry(entry, 9224 + i, i)
                if target:
                    agy_targets.append(target)
    results.extend(agy_targets)

    results.extend(gemini_targets)

    results.append({
        "id": "claude",
        "kind": "claude",
        "name": "Claude",
        "cdp_port": 9224,
        "cdp_url": "http://127.0.0.1:9224",
        "url": "https://claude.ai/settings/usage",
        "icon": "✴️",
        "color": "orange",
        "tag_color": "orange",
    })

    for handle in parse_x_accounts(x_account):
        results.append(make_x_target(handle, port=9224))

    results = _merge_extra_targets(results, extra_targets)

    return _apply_target_states(
        results,
        include_codex=include_codex,
        include_claude=include_claude,
        include_gemini=include_gemini,
        include_agy=include_agy,
        include_x=include_x,
        disabled_targets=disabled_targets,
        target_overrides=target_overrides,
        include_disabled=include_disabled,
    )


def get_chrome_instances(
    accounts: list[dict[str, Any]],
    profile_root: str = "/app/quota_browser_data",
    *,
    disabled_ports: Iterable[int | str] | None = None,
    browser_overrides: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """根据账号的 CDP 端口列表生成 Chrome 进程启动参数与实例元信息。"""
    disabled_port_set = {str(p).strip() for p in (disabled_ports or ()) if str(p).strip()}
    overrides = {str(k).strip(): bool(v) for k, v in (browser_overrides or {}).items()}
    ports: list[int] = []
    accounts_by_port: dict[int, list[dict[str, Any]]] = {}
    for acc in accounts:
        p = int(acc.get("cdp_port") or 9224)
        if p not in accounts_by_port:
            ports.append(p)
            accounts_by_port[p] = []
        accounts_by_port[p].append(acc)

    instances: list[dict[str, Any]] = []
    total = len(ports)
    for idx, port in enumerate(ports):
        accs = accounts_by_port[port]
        # 端口 9224 永远使用 root 目录，保证现有单账号历史登录凭证完好保留。
        # 其他独立端口在 profile_root 下创建子目录。
        if port == 9224:
            profile_dir = profile_root
        else:
            profile_dir = f"{profile_root.rstrip('/')}/account_{port}"

        if total == 1:
            pos = "0,0"
            size = "1366,768"
        else:
            pos = f"{(idx * 680) % 1360},0"
            size = "680,768"

        active_accs = [acc for acc in accs if acc.get("enabled", True)]
        urls: list[str] = []
        seen_urls: set[str] = set()
        for acc in active_accs:
            k = acc["kind"]
            if k == "codex":
                startup_url = "https://chatgpt.com/codex"
            elif k == "claude":
                startup_url = "https://claude.ai/"
            elif k == "gemini":
                startup_url = str(acc.get("url") or "https://gemini.google.com/usage")
            elif k == "agy":
                startup_url = str(acc.get("url") or AGY_USAGE_URL)
            elif k == "x":
                startup_url = str(acc.get("url") or "")
            else:
                startup_url = str(acc.get("url") or "")
            if startup_url and startup_url not in seen_urls:
                seen_urls.add(startup_url)
                urls.append(startup_url)
        if not urls:
            urls = ["about:blank"]

        port_key = str(port)
        config_enabled = port_key not in disabled_port_set
        has_override = port_key in overrides
        enabled = overrides[port_key] if has_override else config_enabled

        instances.append({
            "port": port,
            "cdp_url": f"http://127.0.0.1:{port}",
            "profile_dir": profile_dir,
            "pos": pos,
            "size": size,
            "urls": urls,
            "enabled": enabled,
            "config_enabled": config_enabled,
            "has_override": has_override,
            "target_ids": [acc["id"] for acc in accs],
            "active_target_ids": [acc["id"] for acc in active_accs],
        })

    return instances
