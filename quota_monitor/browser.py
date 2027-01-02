"""浏览器实例（Chrome CDP 进程）生命周期管理与配置解析。

统一承担：
1. 根据环境变量与持久化 control_state.json 解析所有目标及浏览器实例状态；
2. 构造与启动 Chrome 进程（替代容器入口脚本中的重复拼装逻辑）；
3. 运行时按 CDP 端口在线/下线 Chrome 实例，并在停用特定账号目标时关闭其冗余标签页。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from .core import (
    env_flag,
    get_chrome_instances,
    load_control_state,
    parse_csv_set,
    provider_kind,
    resolve_accounts,
)


def resolve_runtime_topology(
    *,
    data_dir: Path | None = None,
    profile_dir: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """解析完整目标列表、有效活跃目标、浏览器实例及持久化覆盖状态。"""
    resolved_data_dir = data_dir or Path(os.getenv("QUOTA_DATA_DIR", "/app/quota_data"))
    resolved_profile_dir = profile_dir or os.getenv("QUOTA_PROFILE_DIR", "/app/quota_browser_data")
    state = load_control_state(resolved_data_dir / "control_state.json")

    x_account = os.getenv("QUOTA_X_ACCOUNTS") or os.getenv("QUOTA_X_ACCOUNT", "thsottiaux")
    all_targets = resolve_accounts(
        raw_accounts=os.getenv("QUOTA_ACCOUNTS"),
        raw_codex_accounts=os.getenv("QUOTA_CODEX_ACCOUNTS"),
        raw_gemini_accounts=os.getenv("QUOTA_GEMINI_ACCOUNTS"),
        raw_agy_accounts=os.getenv("QUOTA_AGY_ACCOUNTS"),
        x_account=x_account,
        include_claude=env_flag("QUOTA_CLAUDE_ENABLED", True),
        include_codex=env_flag("QUOTA_CODEX_ENABLED", True),
        include_gemini=env_flag("QUOTA_GEMINI_ENABLED", True),
        include_agy=env_flag("QUOTA_AGY_ENABLED", True),
        include_x=env_flag("QUOTA_X_ENABLED", True),
        disabled_targets=parse_csv_set(os.getenv("QUOTA_DISABLED_TARGETS")),
        target_overrides=state.get("targets"),
        extra_targets=state.get("extra_targets"),
        include_disabled=True,
    )

    instances = get_chrome_instances(
        all_targets,
        profile_root=resolved_profile_dir,
        disabled_ports=parse_csv_set(os.getenv("QUOTA_DISABLED_BROWSERS")),
        browser_overrides=state.get("browsers"),
    )
    browser_enabled_map = {int(inst["port"]): bool(inst["enabled"]) for inst in instances}

    active_targets: list[dict[str, Any]] = []
    for target in all_targets:
        port = int(target.get("cdp_port") or 9224)
        browser_enabled = browser_enabled_map.get(port, True)
        target["browser_enabled"] = browser_enabled
        target["effective_enabled"] = bool(target.get("enabled", True)) and browser_enabled
        if target["effective_enabled"]:
            active_targets.append(target)

    return all_targets, active_targets, instances, state


def prepare_profile_dir(profile_dir: str | Path) -> None:
    """准备浏览器 profile 目录：清理单例锁并复位异常退出标记，避免崩溃恢复弹窗。"""
    root = Path(profile_dir)
    root.mkdir(parents=True, exist_ok=True)
    for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (root / lock_name).unlink(missing_ok=True)
        except OSError:
            pass

    for pref_path in (root / "Default" / "Preferences", root / "Preferences"):
        if not pref_path.is_file():
            continue
        try:
            data = json.loads(pref_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        profile_section = data.get("profile")
        if isinstance(profile_section, dict):
            profile_section["exit_type"] = "Normal"
            profile_section["exited_cleanly"] = True
            try:
                pref_path.write_text(json.dumps(data), encoding="utf-8")
            except OSError:
                pass


def _should_lazy_start_pages(data_dir: Path | None = None) -> bool:
    """在已激活自动采集且启用页面休眠时，冷启动仅开 about:blank，交由采集循环串行唤醒。

    避免容器重启瞬间多个 Chrome 实例并发加载 5+ 个重型 SPA 冲高宿主机内存峰值；
    首次人工登录阶段（ATTACH_ENABLED 不存在）仍正常打开各账号起始页以便 noVNC 登录。
    """
    resolved_data_dir = data_dir or Path(os.getenv("QUOTA_DATA_DIR", "/app/quota_data"))
    return (
        (resolved_data_dir / "ATTACH_ENABLED").exists()
        and env_flag("QUOTA_PAGE_HIBERNATE", True)
        and env_flag("QUOTA_LAZY_STARTUP", True)
    )


def build_chrome_command(
    instance: dict[str, Any],
    *,
    chrome_bin: str | None = None,
    proxy_server: str | None = None,
    lazy_startup: bool = False,
) -> list[str]:
    """生成单个 Chrome CDP 实例的启动命令行。"""
    binary = chrome_bin or os.getenv("QUOTA_CHROME_BIN", "/usr/bin/webdock-chrome")
    proxy = proxy_server if proxy_server is not None else os.getenv("CHROME_PROXY_SERVER", "")
    port = int(instance["port"])
    args = [
        binary,
        f"--user-data-dir={instance['profile_dir']}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--disable-dev-shm-usage",
        "--no-sandbox",
        f"--window-position={instance['pos']}",
        f"--window-size={instance['size']}",
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--disable-audio-output",
        "--js-flags=--max-old-space-size=512",
        "--disable-features=OmniboxPopupAimWebUI,OptimizationHints,MediaRouter,Translate",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-domain-reliability",
    ]
    if proxy.strip():
        args.append(f"--proxy-server={proxy.strip()}")
    if lazy_startup:
        urls = ["about:blank"]
    else:
        urls = [str(u).strip() for u in (instance.get("urls") or []) if str(u).strip()]
    args.extend(urls or ["about:blank"])
    return args


def find_browser_pids(port: int, *, proc_root: Path = Path("/proc")) -> list[int]:
    """查找监听指定 CDP 端口的 Chrome 主进程 PID（排除 renderer/gpu 等子进程）。"""
    if not proc_root.is_dir():
        return []
    port_flag = f"--remote-debugging-port={int(port)}"
    pids: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", errors="ignore") for p in raw.split(b"\x00") if p]
        if port_flag not in parts:
            continue
        if any(arg.startswith("--type=") for arg in parts):
            continue
        pids.append(int(entry.name))
    return sorted(pids)


def is_browser_running(port: int, *, proc_root: Path = Path("/proc")) -> bool:
    """判断指定 CDP 端口的 Chrome 主进程是否存活。"""
    return bool(find_browser_pids(port, proc_root=proc_root))


def start_browser_instance(
    instance: dict[str, Any],
    *,
    logs_dir: str | Path | None = None,
    chrome_bin: str | None = None,
    proxy_server: str | None = None,
    proc_root: Path = Path("/proc"),
    lazy_startup: bool | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """启动指定浏览器实例（若已在运行则直接复用）。"""
    port = int(instance["port"])
    existing = find_browser_pids(port, proc_root=proc_root)
    if existing:
        return {"port": port, "running": True, "already_running": True, "pids": existing}

    binary = chrome_bin or os.getenv("QUOTA_CHROME_BIN", "/usr/bin/webdock-chrome")
    if not (Path(binary).is_file() or shutil.which(binary)):
        raise FileNotFoundError(f"Chrome binary not found: {binary}")

    prepare_profile_dir(instance["profile_dir"])
    log_root = Path(logs_dir or os.getenv("QUOTA_LOGS_DIR", "/app/quota_logs"))
    log_root.mkdir(parents=True, exist_ok=True)
    log_path = log_root / ("chrome.log" if port == 9224 else f"chrome_{port}.log")

    use_lazy = _should_lazy_start_pages(data_dir) if lazy_startup is None else bool(lazy_startup)
    cmd = build_chrome_command(
        instance,
        chrome_bin=binary,
        proxy_server=proxy_server,
        lazy_startup=use_lazy,
    )
    with open(log_path, "ab") as log_fp:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    return {
        "port": port,
        "running": True,
        "already_running": False,
        "pid": proc.pid,
        "log_file": str(log_path),
    }


def _reap_pid(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def _pid_alive(pid: int) -> bool:
    _reap_pid(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_browser_instance(
    port: int,
    *,
    timeout: float = 5.0,
    proc_root: Path = Path("/proc"),
) -> dict[str, Any]:
    """优雅下线指定 CDP 端口对应的 Chrome 主进程。"""
    pids = find_browser_pids(port, proc_root=proc_root)
    if not pids:
        return {"port": port, "running": False, "stopped_pids": []}

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    deadline = time.monotonic() + max(0.1, timeout)
    remaining = list(pids)
    while remaining and time.monotonic() < deadline:
        remaining = [pid for pid in remaining if _pid_alive(pid)]
        if remaining:
            time.sleep(0.1)

    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _reap_pid(pid)

    return {"port": port, "running": False, "stopped_pids": pids}


def _x_target_handle(target: dict[str, Any] | str) -> str:
    if isinstance(target, dict):
        if target.get("account"):
            return str(target["account"]).strip().lstrip("@")
        provider = str(target.get("id") or "")
    else:
        provider = str(target)
    if provider.lower().startswith("x-"):
        return provider[2:].strip().lstrip("@")
    return ""


def url_matches_target(url: str, target: dict[str, Any] | str) -> bool:
    """判断标签页 URL 是否归属指定监控目标。"""
    if isinstance(target, str):
        provider = target
        kind = provider_kind(provider)
    else:
        provider = str(target["id"])
        kind = str(target.get("kind") or provider_kind(provider))

    lowered = str(url or "").lower()
    if "about:blank" in lowered:
        return f"quota-target={provider.lower()}" in lowered
    if kind == "x":
        handle = _x_target_handle(target).lower()
        if handle:
            return bool(re.search(rf"x\.com/{re.escape(handle)}(?:$|[/?#])", lowered))
        return "x.com/" in lowered
    if kind == "codex":
        return "codex" in lowered or "chatgpt.com" in lowered
    if kind == "claude":
        return "claude.ai" in lowered
    if kind == "gemini":
        return "gemini.google.com" in lowered
    if kind == "agy":
        return "antigravity.google.com" in lowered
    return kind in lowered


def close_target_tabs_via_cdp(
    port: int,
    target: dict[str, Any],
    *,
    active_kinds_on_port: set[str] | None = None,
    timeout: float = 1.5,
) -> int:
    """通过 Chrome 原生 CDP HTTP 接口关闭已停用目标的标签页（不占用 Playwright）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/json/list", timeout=timeout) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 浏览器未在线或刚下线时直接跳过
        return 0

    if not isinstance(tabs, list):
        return 0

    closed = 0
    kind = str(target.get("kind") or provider_kind(target["id"]))
    active_kinds = active_kinds_on_port or set()
    target_anchor = f"quota-target={str(target['id']).lower()}"

    for tab in tabs:
        if not isinstance(tab, dict) or tab.get("type") != "page":
            continue
        tab_id = tab.get("id")
        tab_url = str(tab.get("url") or "")
        if not tab_id:
            continue
        lowered = tab_url.lower()
        should_close = False
        if "about:blank" in lowered:
            should_close = target_anchor in lowered
        elif kind == "x" and _x_target_handle(target):
            should_close = url_matches_target(tab_url, target)
        elif kind not in active_kinds and url_matches_target(tab_url, target):
            should_close = True
        if not should_close:
            continue
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{int(port)}/json/close/{tab_id}",
                timeout=timeout,
            ):
                closed += 1
        except Exception:  # noqa: BLE001
            pass
    return closed


def launch_enabled_instances() -> list[dict[str, Any]]:
    """启动当前所有已启用的浏览器实例（供容器入口脚本调用）。"""
    _, _, instances, _ = resolve_runtime_topology()
    results: list[dict[str, Any]] = []
    for inst in instances:
        if not inst.get("enabled", True):
            continue
        results.append(start_browser_instance(inst))
    return results


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    cmd = args[0] if args else "launch-enabled"
    if cmd == "launch-enabled":
        launched = launch_enabled_instances()
        print(json.dumps(launched, ensure_ascii=False))
        return 0
    if cmd == "topology":
        all_targets, active_targets, instances, _ = resolve_runtime_topology()
        print(json.dumps({
            "targets": all_targets,
            "active_target_ids": [t["id"] for t in active_targets],
            "browsers": instances,
        }, ensure_ascii=False, indent=2))
        return 0
    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
