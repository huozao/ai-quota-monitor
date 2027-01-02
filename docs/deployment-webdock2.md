# WebDock2 生产环境部署与运维说明 (Runbook)

本文档记录 `ai-quota-monitor` 在宿主机 `webdock2`（Windows 11 WSL2 Ubuntu-24.04）上的生产拓扑、配置方式、数据持久化与断电自愈机制。用于在新设备上快速迁移、标准化部署及避免重复排障。

---

## 1. 架构拓扑与链路

```
[ChatGPT / Claude / Gemini / Antigravity / X]
         ▲
         │ (出境代理: host.docker.internal:7897 / mihomo)
┌────────┴──────────────────────────────────────────────────────┐
│ webdock2 (WSL2 Ubuntu-24.04-WebDock)                         │
│                                                               │
│  Docker 容器: quota-monitor (ghcr.io/huozao/ai-quota-monitor) │
│   ├── DISPLAY=:101 (Xvfb 1366x768, x11vnc :5902, noVNC :6082) │
│   ├── Chrome #1 (port 9224): 主账号 codex (ishell168) + claude│
│   ├── Chrome #2 (port 9225): 辅账号 codex_2 + agy + gemini (www.nada.cn)│
│   ├── FastAPI 服务 (port 8001 -> 宿主机 18002)                │
│   └── SQLite & 截图持久化卷                                   │
└───────────────────────────────────────────────────────────────┘
         ▲                                     │ (HTTP 投递)
         │ (SSH 反向隧道: 16094 / 16093)        ▼
┌────────┴──────────────────────────────────────────────────────┐
│ txecs (公网节点)                                              │
│   ├── Nginx 反代: /console/quota/api/ -> webdock2:18002       │
│   ├── 控制台静态页: https://hydwang.xyz/console/quota/        │
│   └── 通知中枢: business-cn-backend-api-1 (Feishu Card 2.0)   │
└───────────────────────────────────────────────────────────────┘
```

---

## 2. 宿主机数据卷与持久化规划

生产宿主机将关键数据映射至 `/var/lib/webdock/`（或 `/var/lib/ai-quota-monitor/`）：

| 宿主机路径 | 容器内挂载路径 | 作用与生命周期 |
|---|---|---|
| `/var/lib/webdock/quota_browser_data` | `/app/quota_browser_data` | **主账号 Chrome Profile**：端口 9224 浏览器数据，存放主账号 Cookie 与登录态。**严禁清理！** |
| `/var/lib/webdock/quota_browser_data/account_9225` | `/app/quota_browser_data/account_9225` | **辅账号 Chrome Profile**：端口 9225 独立浏览器数据，隔离辅账号 Cookie。**严禁清理！** |
| `/var/lib/webdock/quota_data` | `/app/quota_data` | 运行状态数据，包含 SQLite 库（`quota.sqlite3`）、现场截图目录（`screenshots/`）。 |
| `/var/lib/webdock/quota_data/ATTACH_ENABLED` | `/app/quota_data/ATTACH_ENABLED` | **采集使能门控文件**：人工在 noVNC 完成登录后 `touch` 创建。缺失时容器只跑浏览器不触发 Playwright attach。 |
| `/var/lib/webdock/quota_data/control_state.json` | `/app/quota_data/control_state.json` | **运行时开关覆盖状态**：记录通过管理页或 API 启停的账号目标与浏览器实例覆盖状态，容器重启后保持生效。 |
| `/var/log/webdock/quota_logs` | `/app/quota_logs` | Xvfb、x11vnc、noVNC 及多 Chrome 实例标准输出日志。 |

> [!IMPORTANT]
> 浏览器的 Cookie 和 LocalStorage 均保存在宿主机卷中。设备遭遇断电或容器重启时，浏览器 Profile 完好无损，开机后无需重新登录。

---

## 3. 环境变量与配置参数 (`compose.yml`)

在 webdock2 的 `/opt/webdock/deploy/laptop/.env` 中配置：

```bash
# 镜像标签（生产采用 GitHub Actions 构建的不可变 SHA 镜像）
QUOTA_IMAGE=ghcr.io/huozao/ai-quota-monitor:sha-<commit_sha>

# 基础显示与安全
DISPLAY_WIDTH=1366
DISPLAY_HEIGHT=768
VNC_PASSWORD=<自定义强密码>

# 代理设置（指向宿主机的本地代理网关，访问 ChatGPT/Claude 必需）
CHROME_PROXY_SERVER=http://host.docker.internal:7897

# 多账号声明（支持 QUOTA_CODEX_ACCOUNTS 简写，或使用 QUOTA_ACCOUNTS JSON 声明多平台与账号归组）
# 端口 9224 为首实例（ishell168），9225 为次实例（www.nada.cn，各占一半屏幕 680x768 并列排布）
# 现行生产通过 QUOTA_ACCOUNTS 配置 codex / codex_2 / agy / gemini / claude / x-thsottiaux 及 group 归组：
# QUOTA_ACCOUNTS=[{"id":"codex","kind":"codex","port":9224,"name":"Codex (ishell168)","group":"ishell168"},{"id":"codex_2","kind":"codex","port":9225,"name":"Codex (www.nada.cn)","group":"www.nada.cn"},{"id":"agy","kind":"agy","port":9225,"name":"Antigravity (www.nada.cn)","group":"www.nada.cn"},{"id":"gemini","kind":"gemini","port":9225,"name":"Gemini (www.nada.cn)","group":"www.nada.cn"},{"id":"claude","kind":"claude","port":9224,"name":"Claude","group":"ishell168"},{"id":"x-thsottiaux","kind":"x","port":9224,"account":"thsottiaux","name":"@thsottiaux"}]
QUOTA_CODEX_ACCOUNTS="codex:9224:ishell168,codex_2:9225:www.nada.cn"

# 账号与浏览器容器开关（默认值均为 true / 空；可在管理页 /v1/quota/manage 运行时覆盖）
QUOTA_CODEX_ENABLED=true
QUOTA_CLAUDE_ENABLED=true
QUOTA_GEMINI_ENABLED=true
QUOTA_AGY_ENABLED=true
QUOTA_X_ENABLED=true
QUOTA_DISABLED_TARGETS=
QUOTA_DISABLED_BROWSERS=

# 轮询策略、页面休眠、冷启动按需加载与保留周期
QUOTA_POLL_MINUTES_MIN=20
QUOTA_POLL_MINUTES_MAX=30
QUOTA_PAGE_SETTLE_SECONDS=5
QUOTA_PAGE_HIBERNATE=true
QUOTA_LAZY_STARTUP=true
QUOTA_RETENTION_DAYS=7
QUOTA_REPORT_TIMES="08:00,13:00,20:00"

# 外部展示与通知中枢
QUOTA_PUBLIC_API_PREFIX=/console/quota/api
QUOTA_PUBLIC_LINK=https://hydwang.xyz/console/quota/
NOTIFY_ENDPOINT=http://host.docker.internal:18020/v1/internal/notify/send
NOTIFY_SOURCE_TOKEN=<通知来源Token>
```

Docker Compose 服务定义关键属性（统一工程门控）：
```yaml
services:
  quota-monitor:
    image: ${QUOTA_IMAGE:-ghcr.io/huozao/ai-quota-monitor:latest}
    container_name: quota-monitor
    restart: unless-stopped
    profiles: ["quota"]
    security_opt:
      - seccomp=unconfined
    shm_size: "2gb"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    ports:
      - "127.0.0.1:18002:8001"
      - "127.0.0.1:6082:6082"
    volumes:
      - /var/lib/webdock/quota_browser_data:/app/quota_browser_data
      - /var/lib/webdock/quota_data:/app/quota_data
      - /var/log/webdock/quota_logs:/app/quota_logs
```

---

## 4. 断电与冷重启自愈设计 (Power Loss & Auto-Recovery)

当宿主机因停电整机断电并在来电后开机时，系统设计具备如下自愈链条：

1. **Docker 守护进程与容器自动拉起**：
   - 容器设置了 `restart: unless-stopped`，Docker 随 WSL 启动后自动拉起 `quota-monitor`。
   - WebDock2 的宿主机单元来自 `huozao/webdock` 的 `deploy/laptop/webdock.service`。正常关闭时用 `docker compose stop --timeout=4` 停止容器。下次启动前仅清理 Compose 项目 `webdock` 下状态为 `dead` 的容器，再按现有镜像 pin 拉起。清理命令保留采集数据库和浏览器数据卷。
2. **Xvfb 残留锁自动探测与安全清理**：
   - 非正常断电可能在容器层残留 `/tmp/.X101-lock` 和 `/tmp/.X11-unix/X101`。
   - `docker/quota-entrypoint.sh` 在启动前探测锁持有的 PID，**仅当该 PID 不存在或处于 Zombie 状态时才执行安全清理**，杜绝了误删正在运行的 X 服务的风险，同时避免因陈旧锁导致 Xvfb 起不来而假死。
3. **多 Chrome 实例分屏拉起**：
   - 入口脚本根据 `QUOTA_CODEX_ACCOUNTS` 自动计算分屏坐标（`0,0 680x768` 与 `680,0 680x768`），分别挂载独立 profile 并监听 CDP 端口（`9224` 与 `9225`）。
4. **健康检查多端口校验**：
   - `/healthz` 遍历检查所有声明的 CDP 端口（`browser_cdp_ports: {"9224": true, "9225": true}`），任一浏览器未就绪则返回 `503`，确保监控不会误报健康状态。
5. **门控文件与采集恢复**：
   - 数据卷中的 `ATTACH_ENABLED` 持久存在，采集循环 `_loop` 检测到后自动开始定时轮询。
6. **轻量页面休眠与内存释放**：
   - 每次采集完成后标签页切至 `about:blank#quota-target=<id>` 并主动触发 V8/Native GC，使长期空闲时的 Chrome 渲染进程物理内存（RSS）由 ~200MB 降至 ~20MB。
   - 遇到 `auth_required` / `blocked` 时自动保持原页面不休眠，方便用户在 noVNC 桌面中直观查看登录状态并完成认证。

---

## 5. 新设备部署全流程 (New Setup Checklist)

在新机器上执行部署的步骤：

1. **准备宿主机目录**：
   ```bash
   sudo mkdir -p /var/lib/webdock/quota_browser_data /var/lib/webdock/quota_data /var/log/webdock/quota_logs
   sudo chown -R 1000:1000 /var/lib/webdock/quota_browser_data /var/lib/webdock/quota_data /var/log/webdock/quota_logs
   ```
2. **写入配置文件**：
   按照第 3 节配置 `.env` 与 `compose.yml`。
3. **拉取镜像并启动**：
   ```bash
   docker compose --profile quota up -d
   ```
4. **人工完成初次登录**：
   - 浏览器打开 `http://<宿主机IP>:6082` 进入 noVNC 桌面。
   - 左侧窗口登录主账号（`ishell168`），并打开 Claude；右侧窗口登录辅账号（`www.nada.cn`）。
   - 确认各账号均能正常看到额度页面。
5. **激活采集门控**：
   ```bash
   touch /var/lib/webdock/quota_data/ATTACH_ENABLED
   ```
6. **就绪验证**：
   ```bash
   # 验证健康检查及两个 CDP 端口就绪
   curl -s http://127.0.0.1:18002/healthz | jq .
   # 查看采集记录入库
   docker exec quota-monitor python -c "import sqlite3; [print(r) for r in sqlite3.connect('/app/quota_data/quota.sqlite3').execute('SELECT id,provider,status,captured_at FROM captures ORDER BY id DESC LIMIT 4')]"
   ```

---

## 6. 排障取证与规范 (Runbook)

- **Codex 套餐额度窗口**：Plus 页面通常显示 `5-hour limit` 与 `Weekly limit`；Free 页面可显示
  `Monthly usage limit`、`Resets in ...` 和剩余百分比。采集器按独立额度标题分段，分别写入
  `remaining` / `reset_at`、`weekly_remaining` / `weekly_reset_at` 或
  `monthly_remaining` / `monthly_reset_at`，并为重置文案生成对应的 `_iso` 字段。Monthly-only
  页有有效剩余百分比时状态为 `healthy`；API 卡片只显示适用的月额度项。不要把 `Usage limit resets`
  下的 `weekly limit` 说明文字或 `History / Past 30 days` 当成周额度标题/周重置时间。
- **判断是否前端 SPA 改版**：
  不要凭空猜测，直接读取当前数据库内保存的原始渲染文字：
  ```bash
  docker exec quota-monitor python -c "import sqlite3; print(sqlite3.connect('/app/quota_data/quota.sqlite3').execute('SELECT text FROM captures WHERE provider=\"codex\" ORDER BY id DESC LIMIT 1').fetchone()[0])"
  ```
- **检查现场截图**：
  访问 `http://127.0.0.1:18002/v1/quota/captures/<id>/screenshot`，查看页面现场真实画面。
- **状态流转说明**：
  - `healthy`：额度与关键小节完整解析。
  - `partial`：解析出部分辅助信息（如手动重置次数），但核心额度百分比缺失（多为页面文案改版）。
  - `loading`：页面正在加载中（网络延迟），下一轮轮询会自动重试。
  - `auth_required`：页面重定向至登录墙，需人工在 noVNC 重新认证。
  - `blocked`：访问受限或触发人机验证（如 Cloudflare Turnstile 质询盾），严禁休眠并保持现场供人工直接点击通过。
  - `schema_changed`：未识别到任何有效字段，页面结构发生彻底变更（同样跳过休眠保留现场）。
  - **休眠门禁原则**：仅在 `healthy` / `partial` 成功解析时进入 `about:blank` 轻量休眠；遇到上述任何非健康状态时严格保留真实页面，避免休眠卡片掩盖人机验证或异常现场。

---

## 7. 典型案例与设计意图 (Case Studies)

### 案例 1：2026-10 ChatGPT 额度页改版与小节锚定
- **现象**：国庆停电后重启，日报中 Codex 账号显示「5h: 暂无数据，周额度: 暂无数据，partial」，但现场截图实际显示完整额度。
- **根因**：OpenAI 调整了前端 DOM 文本渲染：
  - 5h 小节由旧版 `5-hour usage limit` 变为 `5-hour limit\nResets in <time>\n<num>% left`。
  - 周限额小节由旧版 `Weekly limit` 变为同构的 `Weekly limit\nResets in <time>\n<num>% left`。
  - 原正则按 `remaining` 匹配导致漏检 `left`，且全页首条 `Resets in` 会因小节未锚定而错位。
- **解法**：
  1. `quota_monitor/core.py` 中的 `CODEX_SECTIONS` 支持元组多候选标记：`("five_hour", ("5-hour limit", "5-hour usage limit"))`。
  2. `section_resets` 动态搜索首个匹配标记并确定各小节文本块区间。
  3. `quota_monitor/app.py` 优先从小节块中按 `(?:remaining|left)` 提取剩余百分比，并支持 Credits 数值前置/后置。

### 案例 2：观察位（@thsottiaux）动态双语呈现
- **设计意图**：针对 X 观察位的发布动态，英文保留为主要展示文本，中文翻译作为辅助说明。
- **排版约定**：
  - 飞书卡片：正文为主，中文设为浅灰细字 `<font color='grey'>翻译：{text_zh}</font>`。
  - 网页控制台（`https://hydwang.xyz/console/quota/`）：主段落展示英文原文，下方附 `<p class="post-zh" style="color:var(--muted);font-size:.82rem;margin:2px 0 6px;line-height:1.45;">翻译：${text_zh}</p>`。
- **翻译通道**：通过 `translate.googleapis.com` 请求（受 `CHROME_PROXY_SERVER` 路由代理保护），采用内存 LRU 缓存（256 条）避免重复调用与网络抖动。

### 案例 3：容器刚重启首轮采集的 SPA 渲染延迟与骨架屏轮询优化
- **实测观察**：容器冷启动后首轮采集可能因 Chrome 9225 尚未完成首屏 JS 水合（DOM innerText 暂时为空或显示 "Loading usage settings…"）返回单次 `partial` / `loading`。
- **2026-10-29 演进**：在 `_capture` 中增加 SPA 异步数据加载与骨架屏轮询等待机制。若遇到 `loading` 状态，以 1.5s 间隔轮询等待最多 15s；若仍未就绪则自动触发单次 `page.reload` 补救重试（类似人工刷新机制），彻底避免首屏加载慢或 React 临时骨架屏被直接落库记录为 loading。无需人工进入 noVNC 手动刷新。

### 案例 4：2026-10 页面轻量休眠、内存暴降 60% 与孤儿标签页治理
- **背景与诉求**：双 Chrome 实例（9224 主账号 3 个标签页 + 9225 辅账号 1 个标签页）长期挂载 React 重型单页应用（ChatGPT / Claude / X），导致渲染进程虚拟 DOM 与 JS 堆内存持续累积，容器内存占用高达 2.22 GiB (19%)。用户希望降低常驻内存。
- **技术选型权衡**：
  - *为何不采用按需杀死 Chrome 进程？* 每次冷启动访问受强反爬保护的 ChatGPT / Claude 时，极易触发 Cloudflare Turnstile 人机验证质询盾导致自动化采集失败；且冷启动会导致 noVNC 人工登录与观察机制断层。
  - *方案 A（轻量休眠）*：浏览器进程保持在线，采集完成后标签页切至 `about:blank#quota-target=<id>` 并触发 CDP V8/Native 垃圾回收（`HeapProfiler.collectGarbage` + `Memory.forciblyPurgeJavaScriptMemory`）。轮询触发时自动唤醒回额度页；发生认证异常（`auth_required` / `blocked`）时强制跳过休眠，保持原登录界面供人工排查。
- **踩坑与实战演进**：
  1. *Chrome 崩溃恢复气泡（Restore pages?）*：非正常停止容器导致 Chrome 记录异常退出标记。启动时若触发 Session Restore 会自动恢复旧页面导致标签页倍增。解法：在 `docker/quota-entrypoint.sh` 启动前用 Python 重置 `Preferences` 里的 `exit_type: "Normal"`，并注入启动参数 `--hide-crash-restore-bubble`。
  2. *孤儿标签页（多余页面）清扫*：旧逻辑仅清理同一 target 的同源重复页，无法清理崩溃恢复产生的未认领页面。解法：在 `quota_monitor/app.py` 中记录 `claimed_pages`，每轮循环结束后将所有未被合法 target 认领的多余页面执行 `page.close()`，严格保证 9224 端口精确 3 个标签页、9225 端口精确 1 个标签页。
- **实测指标（2026-10-10 实测）**：
  - 容器内存由 **2.22 GiB (19%)** 暴跌至 **901 MiB ~ 1.28 GiB**（内存净降幅达 40%~60%，节约超过 1GB 物理内存）；
  - 空闲 CPU 占用由原本的 13% 降至 **0.26% ~ 0.28%**；
  - 活跃 PIDS 由 412 降至 306~347。

### 案例 5：2026-10 部署配置漂移事故与 SSOT（SOPS）权威闭环
- **事故现象**：宿主机更新 webdock 容器后，ai-quota-monitor 突发推文翻译丢失、周趋势图 404、辅账号 codex_2 停采、主账号额度百分比缺失（返回 None）。
- **根因分析**：
  - 宿主机 `/opt/webdock/deploy/laptop/.env` 并非权威正本，而是由 `infra` 仓库 `render.sh webdock2` 从 `secrets/webdock2.enc.env` 解密单向生成。
  - 此前 quota-monitor 新增的多账号（`QUOTA_CODEX_ACCOUNTS`）及休眠配置直接在宿主机 `.env` 热修生效，未回写 `infra` 的 SOPS 加密文件；且镜像 pin 仍停留在 9 月旧版。
  - webdock 正常部署执行 `render.sh` 时，完全忠实地按照 `infra` 主线重新生成 `.env`，导致宿主机手写配置被冲掉、镜像被强行降级回 9 月旧版。
- **解法与铁律**：
  1. 严格贯彻 **Git 为唯一权威源（SSOT）**：所有宿主机环境配置必须通过 `sops set` 写入 `infra/secrets/webdock2.enc.env` 并合入 `main`，严禁在宿主机脱离 Git 长期维护手写配置。
  2. 部署时通过 `render.sh` 统一安全下发，确保任意服务重建都不会造成配置回退。

### 案例 6：Cloudflare 验证盾识别（blocked）、休眠门禁白名单收紧与人机认证协同
- **设计缺陷与现象**：
  - Claude 触发 Cloudflare Turnstile 人机验证盾（`Performing security verification`）时，原正则仅识别 `log in` / `sign in` 为 `auth_required`，缺少拦截关键词匹配，导致将其错误判定为 `schema_changed`。
  - 原休眠门禁采用黑名单豁免（`not in ("auth_required", "blocked")`），漏过了 `schema_changed`，导致页面在截图后立马切至 `about:blank#quota-target=claude` 休眠卡片，掩盖了真实质询盾现场。
  - 用户在 noVNC 打开后台浏览器时只见休眠卡片，不见验证盾，无法手动点击；下轮轮询唤醒时再次撞盾，陷入死循环。
- **解法**：
  1. `_parse` 与 `_parse_posts` 增加 Cloudflare / Turnstile 质询文案匹配，准确返回 `status = "blocked"`。
  2. 休眠门禁全面收紧为**白名单模式**：`if PAGE_HIBERNATE and result.get("status") in ("healthy", "partial")`。凡是 `blocked`、`auth_required`、`schema_changed` 等异常状态，**一律禁止休眠，强行保留页面现场留在屏幕上**，确保人工随时在 noVNC 看到并操作。
  3. **人机认证与探测机制**：额度监控器为 20~30 分钟一次的离散轮询（抓完即断开 CDP），在休眠间歇期浏览器为绝对静止纯净状态，人工可随时在 noVNC 点击通过质询；若需长时间复杂认证，可通过删除 `ATTACH_ENABLED` 门控文件彻底暂停轮询探测。

### 案例 7：Claude 历史会话标题干扰登录态识别与 5h/周额度分段解析
- **事故现象与边界条件**：
  - 人工通过 Cloudflare 盾完成验证后，页面进入正常 Usage 界面且能看到额度，但随后的采集却被误判为「需重新登录」（`auth_required`），且 5 小时和周额度无法解析。
  - **根因一（假未登录）**：Claude 侧边栏历史会话列表中含有如「终端CLI登录连接失败」等标题。原 `_parse` 逻辑无边界匹配 `"登录"`，命中会话标题中的文字，导致已登录且展示额度的页面直接返回空字段和 `auth_required`。
  - **根因二（数值前置与小节未分段）**：Claude 现行 UI 渲染文本格式为 `0% used` / `12% used`（数值前置于 `used`），原正则仅支持后置；且文本中包含 `Current session` 与 `This week` 两处 `used`，原逻辑未按小节分别提取，导致周额度缺失；周限额标记缺少 `this week`，引导词 `Starts with your first message` 未适配导致无法识别 `idle`。
- **解法**：
  1. **登录态上下文门禁**：在判定未登录前，优先识别当前是否已处于额度或设置面板视图（`is_usage_view`：包含 `"your usage"`, `"plan limits"`, `"usage limits"`, `"log out"`, `"sign out"`）。若处于面板视图，会话标题中的词汇绝不触发 `auth_required`；真实的未登录页面改用严格引导短语（`"please log in to"`, `"sign up or log in"`, `"enter your email"`, `"请先登录"` 等）。
  2. **小节边界结构化解析**：`CLAUDE_SECTIONS` 周小节标记候选增加 `"this week"`，右边界增加 `"limit resets"`；分别从 `session_block` 提取 5 小时 `used`（`0%`）与 `remaining`（`100%`），从 `weekly_block` 提取周 `weekly_used_percent`（`12%`）与 `weekly_remaining`（`88%`），重置时间准确锚定。
  3. **数值前置与后置双向正则**：`used_pat` 与 `remaining_pat` 调整为兼顾 `0% used` 与 `used: 0%`，提取时统一取 `match.group(1) or match.group(2)`。
  4. **会话空闲态识别**：`_SESSION_IDLE_PATTERNS` 增加 `"starts with your first message"`，准确识别 `session_state: "idle"`。
  5. **DOM 进度条优先**：在 `_capture` 中若检测到 `[role=meter]` 进度条，进一步互补提取与校准。

### 案例 8：2026-10 网页翻译再次消失（控制台页只在同步分支上部署过）
- **现象（2026-10-25 发现）**：X 观察位帖子在飞书卡片里有中文翻译，网页控制台没有。`/v1/quota/latest` 的 `posts[].text_zh` 正常下发，问题不在本仓。
- **根因**：网页是 infra 的 `roles/server/tencent/files/console-quota.html`，由 infra 的 tencent 角色 `apply.sh` 渲染到边缘主机。案例 2 的翻译渲染（infra `85143c9`）只推到了同步分支，从那里 apply 过，从未合入 infra main；2026-10-17 有人为别的改动从 main apply，页面被覆盖回旧版。本仓镜像 pin 走的是另外几次已合入 main 的提交，所以后端一直是新的。
- **处理**：渲染代码已合入 infra main 并重新 apply（线上哈希与仓库一致，2026-10-25 实测）。infra 侧同时加了三道防线：apply/render 拒绝部署 `origin/main` 之外的提交；版本看板漂移检查对比线上 `console-quota.html` 与 main；工作区每日体检列出远端分支上未进 main 的部署改动。
- **教训**：本仓「推到 GitHub」不等于网页生效——控制台页和镜像 pin 都在 infra，必须进 infra **main** 才算交付。改网页显示时同时核对线上文件，不能只看 API 字段。

### 案例 9：2026-10 Claude 验证盾死锁、Playwright 驱动崩溃与 SIGCHLD 劫持致轮询停摆
- **事故现象（2026-10-29 发现）**：监控从 10-28 18:02 后停止采集，控制台无新数据。Uvicorn 依然存活且 `/healthz` 返回 200，但后台采集主协程彻底死锁。
- **根因分析**：
  1. *诱因*：Claude 触发 Cloudflare Turnstile 验证盾，受 `--renderer-process-limit=2` 资源挤压，其渲染进程陷入 `futex_do_wait` 死锁，CDP 通讯失去响应。
  2. *驱动崩溃*：Playwright `connect_over_cdp` 超时 180s 强行断开，底层 Node.js 驱动因未捕获 `Network.setCacheDisabled` 会话关闭异常而触发 `triggerUncaughtException` 退出。
  3. *致命死锁*：`app.py` 中 `_setup_subreaper` 粗暴安装了全局 `signal.signal(signal.SIGCHLD, ...)`，导致 Node.js 退出状态被提前 `waitpid` 收割，绕过了 Python `asyncio` 的 Child Watcher。Playwright 上下文退出时执行 `await proc.communicate()`，陷入对已被收割进程的永久死锁。
  4. *自愈盲区*：旧版 `/healthz` 仅探测端口 TCP，后台协程已死仍误报 200，容器未被 Docker 重启。
- **解法**：
  1. 去除 `_setup_subreaper` 中的全局 `SIGCHLD` 信号劫持，改在循环间隙通过 `reap_zombies()` 安全清理僵尸进程，恢复 `asyncio` 内部子进程生命周期管理。
  2. 移除 entrypoint 中的 `--renderer-process-limit=2`，保持标准 site 隔离，防止多域名单进程锁死。
  3. 强化 `/healthz`：主动校验后台 `_task` 存活状态及心跳周期（超过 `POLL_MAX + 10m` 未推进判定 stalled），异常时返回 503 触发 Docker 自动拉起自愈。
  4. 为 `connect_over_cdp` 显式设置 30s 超时，杜绝 180s 长时间 hang 阻断循环。

### 案例 10：2026-10 X 观察位翻译负缓存毒化与并发限流治理
- **事故现象**：X 观察位在 Tibo 发布多条新推文后，网页控制台与飞书卡片再度丢失中文翻译（`text_zh` 全为 `null`），而更早的历史推文有翻译。
- **根因分析**：
  1. *负缓存毒化*：旧版 `quota_monitor/translate.py` 使用 `@functools.lru_cache` 装饰 `_translate_sync`，在网络偶发抖动或超时返回 `None` 时，`None` 也被存入缓存。后续每轮轮询采集由于推文未变，持续命中 `None` 缓存，导致翻译永久停摆。
  2. *瞬时并发风暴*：采集器通过 `asyncio.gather` 同时并发 5~10 条推文的翻译请求，容易冲垮 Google 免费无鉴权接口并触发 8 秒超时，导致整批新推文全部失败落入 `None` 缓存。
- **解法**：
  1. 移除 `lru_cache`，改用显式正向 LRU 缓存（`collections.OrderedDict`）：**仅当翻译结果有效且非空时写入缓存**，网络超时/异常返回 `None` 时绝不缓存，保留下轮轮询自动重试自愈能力。
  2. 异步翻译入口引入受限并发信号量（`asyncio.Semaphore(2)`）及双重缓存检查，避免瞬时并发打满代理或被接口限流；单次超时放宽至 10s。
  3. 观察位解析（`_parse_posts`）优先继承上一次 healthy capture 中已翻译的旧帖（`known_translations`），消除老推文重复网络调用。
  4. 卡片展示模型（`build_quota_card`）自动尝试从内存缓存补全历史记录中缺失的 `text_zh`。

### 案例 11：2026-12 统一开关控制、多 X 观察位隔离与多线程唤醒治理
- **背景与诉求**：用户希望能在网页端直接关闭 `Claude` 监控、启停任意账号/观察位或下线单个 Chrome 容器实例（释放内存且 `/healthz` 不误报 503），同时新增 Varun Mohan（`@_mohansolo`，Google Antigravity / AGY）作为第二个 X 观察位。
- **关键坑点与工程解法**：
  1. **控制路由反代前缀约束**：`txecs` Nginx 仅将 `/console/quota/api/*` 反代至本服务 `/v1/quota/*`（Authelia 保护）。因此所有管理界面（`/v1/quota/manage`）与控制接口（`/v1/quota/control`、`/v1/quota/targets/*`、`/v1/quota/browsers/*`、`/v1/quota/collect`、`/v1/quota/monitor/enable|disable`）必须全部挂在 `/v1/quota/*` 路径下，才能零改 Nginx 直接穿透 SSO 使用。
  2. **多 X 观察位四层隔离**：
     - 旧版 `url_matches_target` 对 `kind == "x"` 仅检查 `"x.com/" in url`，`get_chrome_instances` 对 `urls` 按 `kind` 去重，`_screenshot` 仅对 `provider == X_PROVIDER` 走 DOM 裁切截长图，`_notify_post` / `_watch_segments` 硬编码全局 `X_ACCOUNT`。
     - 解法：为每个 X 目标按 `x.com/<handle>` 正则边界精确匹配（`_x_target_handle`）、启动 URL 按完整 URL 去重、`_screenshot` / `_capture` / `_notify_post` / `_watch_segments` 全按目标 `provider` 与 `account` 动态解析，`_notify` 用 `stem.rpartition("-")` 保留含 `-` 的 provider ID（避免 `x-_mohansolo` 被截断成 `x`）。
  3. **同步路由线程唤醒异步采集循环的竞态**：
     - FastAPI 同步路由运行在 anyio 线程池，直接调 `_wake_event.set()` 非线程安全；且旧 `_run()` 在循环**末尾**执行 `_wake_event.clear()`，导致采集尾部收到的唤醒被误清后空等 20~30 分钟；同时容器启动第 0 秒 Chrome 尚在绑定端口导致首轮 `connect_over_cdp` `ECONNREFUSED`。
     - 解法：在 `startup()` 记录 `_main_loop`，经 `_trigger_wake()` 走 `call_soon_threadsafe(_wake_event.set)`；将 `_wake_event.clear()` 移至 `get_active_targets()` 之前；`_run()` 启动先轮询等待已启用 CDP 端口就绪（最多 15s）。
  4. **控制台 4 卡并排展示**：`infra` `console-quota.html` 原写死 3 列网格导致第 4 张卡折到长截图下方，已升级为 `repeat(auto-fit, minmax(270px, 1fr))`（同步更新 `infra/tests/test-server-roles.sh` 守卫）。
  5. **休眠锚点含句柄导致 X 目标唤醒死锁（2026-12-05 修复）**：休眠 URL `about:blank#quota-target=x-<handle>` 自带 `<handle>` 子串；`cc65c77` 将 `elif kind == "x" and ...:` 拆成外层 `elif kind == "x":` + 内层 `if handle not in url:` 后，因内层为假且阻断了落入 `elif "about:blank"` 分支，导致 X 标签页首次休眠后永久卡在 `about:blank` 报 `schema_changed` 且无截图。已抽取 `_needs_wake_navigation()` 优先判定 `about:blank` 并对 X URL 做正则路径边界校验。

### 案例 12：2027-01 冷启动多 SPA 并发诱发 16 GB 宿主机 WSL2 换页卡死与按需加载治理
- **现象（2027-01-02 发现）**：在 16 GB 物理内存的 WebDock2（同时运行 `Ubuntu-24.04-WebDock` 11 个容器与 `Ubuntu-24.04-ProductCenter`）上重建 `quota-monitor` 后约 1 分钟，WSL2 VM（`vmmemWSL`）飙至 9.8 GB、CPU 持续 ~266% 满载，宿主机可用内存跌至 ~820 MB，导致 `wsl -d Ubuntu-24.04-WebDock` 持续报 `Wsl/Service/0x8007274c`、`txecs` 隧道超时失联。
- **根因**：旧版 `quota_monitor/browser.py` 启动两个 Chrome 实例时，把所有活跃目标 URL 一次性传给命令行（9224 并发打开 3 个页 + 9225 并发打开 2~3 个页），冷启动瞬间 5~6 个重型 React/SPA 页面同时水合，瞬时内存峰值冲爆宿主机剩余内存，引发 WSL2 剧烈换页死循环。
- **解法（`09f06ff`）**：
  1. 在 `browser.py` 新增 `_should_lazy_start_pages()`：当 `ATTACH_ENABLED` 存在且 `QUOTA_PAGE_HIBERNATE=true`（默认 `QUOTA_LAZY_STARTUP=true`）时，Chrome 冷启动仅打开单个 `about:blank`（首次人工登录阶段无 `ATTACH_ENABLED` 时仍打开各目标起始页）。
  2. 在 `app.py` `_run()` 中优先复用未被认领的裸 `about:blank` 标签页，逐个目标串行 `goto -> _capture -> _hibernate_page`，保证任意时刻最多只有 1 个重型 SPA 处于活跃渲染状态。
- **实测效果**：升级至 `8a33fdc` 承载 6 路活跃采集（含 Codex、Antigravity、Gemini、双 X）重建启动全程零抖动，`quota-monitor` 常驻内存稳定在 **~743 MiB**，宿主机可用内存保持 **4.1 GiB**。

---

## 8. 核心交付准则与部署闭环 (SSOT)

- **GitHub 作为唯一权威源码 (SSOT)**：
  任何逻辑修复、解析器演进或配置调整，在本地通过测试套件充分验证（`pytest`、`compileall`、`git diff --check`）后，**必须提交并推送到 GitHub 源码仓库，严格以 GitHub 源码为准执行**。严禁在生产宿主机上进行任何形式的手工热补丁或文件篡改。
- **标准化容器化交付 (GitOps)**：
  生产环境**最终必须以容器化镜像方式进行部署**。流程严格遵守：
  `本地验证 -> Git Commit & Push -> GitHub Actions 自动构建镜像 (ghcr.io/huozao/ai-quota-monitor:sha-<commit>) -> infra 仓库 SOPS 配置更新镜像 Tag -> 宿主机 render.sh 单向安全下发重启`。杜绝任何配置漂移与部署回退。

---

## 9. 交接与生产验收

### 2027-01-02 Antigravity Web 真实额度监控与按账号聚合多色趋势卡片上线

- **需求与实现**：实测确认个人 Google AI Pro 下 `gemini.google.com/usage`（消费级网页/App 聊天）与 Antigravity（CLI `agy` / App / IDE / Web）为两套独立额度池。在保留 `Gemini (www.nada.cn)` 的同时，在 Chrome #2（端口 `9225`）接入 Antigravity Web 直达页 `https://antigravity.google.com/remote?settingsOpen=true&settingsScreen=Usage`（`kind: "agy"`），同步解析 `Gemini Models`（5h/周）与 `Claude and GPT models`（5h/周）两组真实额度，并在截屏前轻微滚动弹窗使两组模型同屏入镜。
  - **按账号聚合与多色趋势图**：`QUOTA_ACCOUNTS` 新增 `"group"` 字段；`/v1/quota/latest` 与 `/v1/quota/history` 新增 `account_groups` 元数据；新增 `GET /v1/quota/groups/{group_id}/trend.png` 多序列深色趋势图接口（蓝 `Codex`、青绿 `AGY · Gemini`、琥珀橙 `AGY · Claude/GPT`、紫 `Gemini 网页`），飞书日报也按账号组出综合趋势图。
  - **看板前端升级**：`infra` `roles/server/tencent/files/console-quota.html` 升级支持 `accountGroupCard`，将 6 路采集收敛为 4 张横向并排卡片（`ishell168`、`www.nada.cn`、`@thsottiaux`、`Varun Mohan`），卡片内彩色圆点与综合趋势图线条严格同色，底部支持 `📈 综合趋势` 与 `🖥️ Codex` / `🖥️ AGY` / `🖥️ Gemini` 截图一键切换。
- **版本定位**：应用 `main` 提交 `8a33fdce697456981b962a416f5c8502dfabeb9d`，发布运行 [53247840524](https://github.com/huozao/ai-quota-monitor/actions/runs/53247840524)。生产运行版本以容器镜像和 infra 的 `QUOTA_IMAGE` 为准，后续仅改文档的 main 提交无需换版。
- **部署**：infra PR #137 合入 `2d2edfb`（包含 `console-quota.html` 与 `secrets/webdock2.enc.env` 的 `QUOTA_IMAGE` 和带 `group` 的 `QUOTA_ACCOUNTS`）。WebDock2 快进并运行 `scripts/render.sh webdock2` 后仅重建 `quota-monitor`（容器 `34230b84cac3`，镜像摘要 `sha256:5b526568cda2e70972ffb54d3dc5355197a95ecbfa8f58e3d8adaae9482410c4`，主 `webdock` 容器 `2d2854357214` 未重启）；`txecs` 快进并运行 `roles/server/tencent/apply.sh`，`/usr/local/share/site-entry/console-quota.html` SHA256 `e51aee5181d76d6c4e7f1af7d76f1a00b670499c9d9abf3f5494ea2d54bb13e4` 与仓库正本一致，权限 `root:www-data 0640`，`nginx -t` 通过。
- **验收**：本地 125 项测试全部通过。容器 `34230b84cac3` 为 `healthy`（内存 `743.3 MiB`，宿主机可用内存 `4.1 GiB`），`/healthz` 本机与 `txecs` 隧道均返回 HTTP 200。首轮串行自然采集 `17294–17299`（`codex`、`x-thsottiaux`、`x-_mohansolo`、`codex_2`、`agy`、`gemini`）全部 `healthy`，采集后 9224（3 页）与 9225（3 页）全部休眠无孤儿页。经 `txecs` 隧道核对：`agy` 记录 `17298` 准确解析 `Gemini Models`（5h `59%`、周 `89%`）、`Claude and GPT models`（5h `100%`、周 `50%`）及 `Google AI Pro`，置信度 `100%`；`www.nada.cn` 四色综合趋势图（`53,006 B`）与同屏双组 Antigravity 截图（`101,787 B`）均返回 HTTP 200（`image/png`）且视觉核验通过。截至 14:10 SGT 已稳定完成 4 轮以上连续自然休眠唤醒采集（`17294–17323`，6 路全 `healthy`）；13:19 SGT 午报（通知 `id=49`，HTTP 200）已自然送达，附带 `ishell168` 与 `www.nada.cn` 两张账号综合趋势图及 4 张现场截图。
- **已知观察与后续可优化项（暂按用户要求保持现状）**：
  - **Antigravity 相对倒计时与周百分比微抖触发误报**：13:44 SGT 通知 `id=50`（`quota.reset`）由 `agy` 记录 `17310`（`88%`, `4 days, 22 hours`）-> `17316`（`89%`, `4 days, 21 hours`）触发。根因是 `weekly_reset_candidate` 的 `(reset_changed and delta > 0)` 对相对倒计时字符串每小时自然变化敏感，遇 1% 统计微回弹即判定重置。后续改进方向：在 `core.py` 对 `weekly_reset_candidate` / `third_party_weekly_reset_candidate` 改为对比 `*_reset_at_iso` 绝对时间跳变（如延后 > 6 小时）或要求更大 `delta` 阈值（如 `>= 10%`）。
  - **验证边界**：未登录 Authelia 在公网浏览器实时截屏验证页面，已核对 `txecs` 线上 `console-quota.html` 哈希与 `infra main` 一致且 API/PNG 全部 200。

### 2027-01-02 Gemini / Antigravity 额度监控上线与冷启动防 OOM 优化

- **需求与实现**：在 WebDock2 已登录 `www.nada.cn@gmail.com` 的 Chrome #2（CDP 端口 `9225`）上新增 Google Gemini 额度页（`https://gemini.google.com/usage`，与 Antigravity Gemini Pro 共享额度）监控，并同步在网页看板与飞书日报展示。
  - `quota_monitor/core.py`、`browser.py`、`app.py` 原生支持 `gemini` 平台类型、`QUOTA_GEMINI_ACCOUNTS` / `QUOTA_GEMINI_ENABLED` 及 `QUOTA_ACCOUNTS` JSON 配置；支持中英文页面分段解析（`当前用量`/`Current usage`、`每周限额`/`Weekly limit`、方案徽章 `PRO`），并在 `normalize_reset()` 中补齐中文月日时刻（`1月7日15:17`）、24 小时裸时钟（`5:17`）及英文 `Jan 7 at 3:17 PM` / `Wed at 3:17 PM` 归一化；标签页与休眠锚点 `about:blank#quota-target=gemini` 与同端口 `codex_2` 隔离。
  - **冷启动防 OOM 优化**：在已激活 `ATTACH_ENABLED` 且启用 `QUOTA_PAGE_HIBERNATE` 时，Chrome 冷启动仅以 `about:blank` 打开，交由采集循环串行唤醒并立即休眠（并复用裸 `about:blank` 标签页），避免重启瞬间并发渲染 5 个重型 SPA 冲高 16 GB 宿主机内存峰值（未激活 `ATTACH_ENABLED` 的首次人工登录阶段仍照旧打开各账号起始页）。
- **版本定位**：应用 `main` 提交 `d423d0394d1a614af3e6593adc881167ac748247`（Gemini 监控，发布运行 [53238505099](https://github.com/huozao/ai-quota-monitor/actions/runs/53238505099)）及 `09f06ffb214a6608933a3d38b825a1ecca1320d7`（冷启动按需加载优化，发布运行 [53240824851](https://github.com/huozao/ai-quota-monitor/actions/runs/53240824851)）。生产运行版本以容器镜像和 infra 的 `QUOTA_IMAGE` 为准，后续仅改文档的 main 提交无需换版。
- **部署与恢复**：
  - infra PR #134（`9cfa84e`）在 `secrets/webdock2.enc.env` 中设置 `QUOTA_ACCOUNTS` 启用端口 `9225` 的 `Gemini (www.nada.cn)` 并更新镜像 pin；首次冷启动期间因 5 个重型页并发加载叠加宿主机 16 GB 内存余量紧张触发 WSL2 换页抖动，经授权执行 `wsl --shutdown` 并通过 `WebDock2WSLKeepAlive` / `ProductCenterWSLKeepAlive` 完整恢复后，infra PR #135（`759e74c`）进一步将 `QUOTA_IMAGE` 切换至冷启动优化版 `sha-09f06ffb214a6608933a3d38b825a1ecca1320d7`。
  - WebDock2 快进 `main` 到 `759e74c` 并运行 `scripts/render.sh webdock2` 后，仅重建 `quota-monitor`（容器 `7310a3d88127`，镜像摘要 `sha256:c2a7a705f1b9607fa3d0490a161350ab9a12dfcfa9131a19e48f6b5a62c67867`）；主 `webdock` 容器 ID 保持 `2d2854357214` 未重启。未改动 `console-quota.html` 静态页与 nginx 配置（看板卡片由后端 `card.metrics` 与 `provider_order` 自动驱动）。
- **验收**：本地 121 项测试全部通过。容器 `7310a3d88127` 为 `healthy`（内存 `1.089 GiB`，宿主机可用内存 `3.7 GiB`），`/healthz` 本机与 `txecs` 隧道（`127.0.0.1:16094`）均返回 HTTP 200，CDP 9224/9225 均为 `true`。首轮串行自然采集 `17279–17283`（`codex`、`x-thsottiaux`、`x-_mohansolo`、`codex_2`、`gemini`）全部 `healthy`；采集后 Chrome 9224（3 页）与 9225（2 页）全部精准休眠且无孤儿标签页。经 `txecs` 隧道核对 `/v1/quota/history?limit=150`：`provider_order` 为 `['codex', 'codex_2', 'gemini', 'x-thsottiaux', 'x-_mohansolo']`，`gemini` 记录 `17283` 卡片显示 `✦ Gemini (www.nada.cn)`、`当前用量 100%`（`重置 13:17 · 1h 54min`）、`周额度 100%`（`重置 1/7 23:17 · 5d 11h`）与 `方案 PRO`，置信度 `100%`；同轮截图（`38,839 B`）与周趋势图（`49,160 B`）经 `txecs` 隧道均返回 HTTP 200（`image/png`）。
- **验证边界**：未主动触发真实飞书消息，也未验证 Authelia 登录后的公网浏览器渲染；飞书日报与周重置提醒复用统一卡片模型与 `weekly_reset_candidate`，待下一档定时日报自然发送后可在 `/v1/quota/notifications` 核对真实送达记录。

### 2026-12-27 X 跨句重置预告的新加坡时间修复上线

- **问题根因**：`@thsottiaux` 推文 `2136995950824673692`（`2026-12-27 09:21 SGT` / `2026-12-26 17:21 PST`）原文为 `"Plus reset got a bit stuck, but done now. Tomorrow there is another one to celebrate the holidays. Lands by 4pm PST."`，将 `reset`、相对日期 `Tomorrow` 与明确时刻 `by 4pm PST` 拆写在 3 个不同句子中。旧版 `_reset_note()` 要求三要素必须在同一句内，导致该推文在飞书即时提醒（日志 `id=26`）、13:15 日报（日志 `id=27`）和看板卡片中均未生成新加坡时间换算。
- **解析演进**：`_reset_note()` 改为两阶段匹配——优先保持同句匹配；未命中时，在 `reset` 之后的邻近后续句（最多跨 2 句且仅存在唯一时刻）命中重置落地语境（如 `Lands by ...` / `By ...`，并排除 `meeting`、`livestream` 等非重置事件词）时触发跨句换算，且当本句未写 `today`/`tomorrow` 时向前一句继承相对日期（遇到明确星期/日期仍保守跳过）。
- **版本定位**：应用 `main` 提交 `13ce84b0cd6ba8eaec5552ef1693eed6d4701050`，发布运行 [52071168663](https://github.com/huozao/ai-quota-monitor/actions/runs/52071168663)。运行版本以容器镜像和 infra 的 `QUOTA_IMAGE` 为准。后续仅改文档的 main 提交无需换版。
- **部署**：infra PR #128 合入 `5f124664e86d68d6ab22b81b24f2f465c08ee98c`，解密零上下文比对仅 `QUOTA_IMAGE` 变化。WebDock2 快进 `main` 并运行 `scripts/render.sh webdock2` 后，14:55（UTC+8）只重建 `quota-monitor`（容器 `aa3b838b1703`，镜像摘要 `sha256:ffb4c03d0251667709bb9139f6b2dea393a65a8c03048f194d968b3849cd59cc`）。主 `webdock` 容器 ID 仍为 `388b3a21247c` 未重启。render 提示 `runtime.json` 镜像差异，按宿主机权威规则保留现场。未改动静态页与 nginx 配置。
- **验收**：本地 113 项测试全部通过。容器 `aa3b838b1703` 为 `healthy`，`/healthz` 本机与 `txecs` 隧道（`127.0.0.1:16094`）均返回 HTTP 200，CDP 9224/9225 均为 `true`。首轮自然采集 `15961–15964`（`codex`、`x-thsottiaux`、`x-_mohansolo`、`codex_2`）全部 `healthy`。经 `txecs` 隧道核对 `/v1/quota/latest`，旧记录 `15958` 与新记录 `15962` 中推文 `2136995950824673692` 的 `card.posts[].text_zh` 均已显示 `【新加坡时间：最迟 12/28 08:00 重置】`，历史推文 `2136595292728484104` 仍正确显示 `【新加坡时间：最迟 12/27 08:00 重置】`。
- **验证边界**：未主动重发历史推文触发真实飞书消息，也未验证 Authelia 登录后的公网浏览器渲染；飞书即时提醒与日报的新加坡时间附加由 `_watch_note` 统一复用并经本地回归测试覆盖，待 20:00 SGT 日报或后续新推文自然推送后可在 `/v1/quota/notifications` 核对真实送达记录。

### 2026-12-19 X 重置时间句式修复与飞书通知日志上线

- **问题根因**：`@thsottiaux` 推文 `2134162240869916889`（`2026-12-19 13:41 SGT`）原文为 `"OK fine. Reset landing tomorrow by 4pm PST. Merry GPT-6.3 Astra."`。旧版 `_RESET_CLOCK` 仅允许中间词白名单 `land[s]?`（不含 `landing` / `resetting` 等），且强制时区后紧跟标点或行尾，导致该推文未触发新加坡时间换算；同时 `_notify()` 成功时静默返回且未落库，事后无法复查实际发出的飞书卡片文案。
- **版本定位**：应用 `main` 提交 `ce3f6ce8dac117439318e8c58e7f9ede190a529a`，发布运行 [50457082074](https://github.com/huozao/ai-quota-monitor/actions/runs/50457082074)。运行版本以容器镜像和 infra 的 `QUOTA_IMAGE` 为准。后续仅改文档的 main 提交也会触发镜像构建，无需因此换版。
- **部署**：infra PR #125 合入 `fbe1777023247d5667243b5a3660b32b8348c5af`，解密零上下文比对仅 `QUOTA_IMAGE` 变化。WebDock2 快进 `main` 并运行 `scripts/render.sh webdock2` 后，15:03（UTC+8）只重建 `quota-monitor`，镜像摘要 `sha256:09fec10b575ec85044a9049269075a37876e1ef54843c46447aa7a7af6788d1e`。主 `webdock` 容器 ID 仍为 `af23b2387cc8` 未重启。render 提示 `runtime.json` 镜像差异，按宿主机权威规则保留现场。未改动静态页与 nginx 配置。
- **验收**：本地 104 项测试全部通过。容器 `0a6888e25705` 为 `healthy`，`/healthz` 本机与 `txecs` 隧道（`127.0.0.1:16094`）均返回 HTTP 200，CDP 9224/9225 均为 `true`。首轮自然采集 `14314–14317`（`codex`、`x-thsottiaux`、`x-_mohansolo`、`codex_2`）全部 `healthy`。经 `txecs` 隧道查 `/v1/quota/history?limit=150`，旧记录 `14311` 与新记录 `14315` 中推文 `2134162240869916889` 的 `card.posts[].text_zh` 均已显示 `【新加坡时间：最迟 12/20 08:00 重置】`。本机与 `txecs` 隧道访问 `GET /v1/quota/notifications?limit=5` 均返回 HTTP 200（当前为 `count=0`，待后续自然推送后记录真实投递）。
- **验证边界**：未主动重发历史推文触发真实飞书消息，也未验证 Authelia 登录后的公网浏览器页面；飞书即时提醒与日报的日志持久化、剥离 `png_base64` 与凭据脱敏、过期清理和筛选查询由 `tests/test_notifications.py`、`tests/test_watch_sgt.py`、`tests/test_quota_monitor_retention.py` 回归覆盖，待下一次自然推送（如 20:00 SGT 日报或新 X 推文）后再核对 `/v1/quota/notifications` 中的真实记录。
- **复核方法**：
  - 本地：`python -m pytest -q tests/test_watch_sgt.py tests/test_notifications.py`
  - 线上（`webdock2` 或经公网认证后访问 `https://hydwang.xyz/console/quota/api/notifications`）：`curl -sS "http://127.0.0.1:18002/v1/quota/notifications?limit=20"`，可按 `event=quota.x_post` / `quota.daily_report` 与 `status=sent` / `failed` / `skipped` 筛选。

### 2026-12-12 X 重置预告的新加坡时间

- **版本定位**：应用 PR #1 合入 `8dafd419fda0351269e7bffa207a99b45b3b2348`，发布运行 [48984277450](https://github.com/huozao/ai-quota-monitor/actions/runs/48984277450)。运行版本以容器镜像和 infra 的 `QUOTA_IMAGE` 为准。后续仅改文档的 main 提交也会触发镜像构建，无需因此换版。
- **部署**：infra PR #121 合入 `384d05336073c732f84e341d7532f1295c76d4ea`，解密比对仅镜像版本变化。WebDock2 快进 main 并运行 `scripts/render.sh webdock2` 后，22:18:45（UTC+8）只重建 quota-monitor，镜像摘要 `sha256:e4466abf956b7e170bd95c453d634b3a3fa1078ff32ab1f78a5afc19d6b192eb`。主 webdock 容器 ID 未变。render 提示浏览器 runtime.json 与镜像副本有差异，按宿主机权威规则保留现场。txecs 网页哈希与 infra main 一致，无需重发静态页。
- **验收**：本地 92 项通过。容器 healthy，隧道健康检查通过，两个 CDP 均就绪。首轮自然采集 12798–12801 四个目标全部 healthy。线上 HTML 配合隧道历史响应在隔离 Chrome 渲染，旧记录 12795 和新记录 12799 均显示原帖及引用帖的“新加坡时间：最迟 12/12 12:00 重置”，对应 12 月 11 日的 “Reset lands by 8pm PST”。飞书即时提醒和日报仅模拟验证排版，待自然命中后验证真实送达。未验证登录后公网页面。
- **展示约定**：`quota_monitor/app.py` 中 `_reset_note` 识别英文 reset 与明确时刻，按发帖时的太平洋日期计算，支持 today / tomorrow。PT 跟随洛杉矶夏令时，PST、PDT 分别固定为 UTC−8、UTC−7。保留 by 的“最迟”语义。无明确时区、缺少可靠日期或 PT 遇夏令时跳时或重复时刻时省略。仅支持已覆盖的句式，不推断任意日期或多次重置。
- **证据与展示分离**：`_watch_note` 优先正文，回退到引用帖时标注来源，缺时间时用引用帖自身永久链接的 Snowflake。网页用 `build_quota_card` 的 `card.posts[].text_zh` 副本，历史记录可直接显示。即时提醒和日报通过 `_notify_post`、`_watch_segments` 独立追加备注。不要将备注写入原始翻译、缓存或去重键。日报仍只展示最近一条符合条件的帖子。
- **复核方法**：先跑 `python -m pytest -q tests/test_watch_sgt.py`。线上先核对镜像和健康，再查 `/v1/quota/latest` 与看板实际读取的 `/v1/quota/history?limit=150`。小 limit 可能导致部分目标列表为空。排查时区分原帖发布日期、采集时间和重置截止时间，不靠重发旧帖验证。

### 2026-12-11 Codex Free 月额度上线验收

- **代码与发布**：`ai-quota-monitor` `main` 提交 `011b6d448474b780424094e3d908da4417e32a1e`；GitHub Actions 发布运行 `48734337281` 的测试与镜像构建均成功。WebDock2 固定运行镜像 `ghcr.io/huozao/ai-quota-monitor:sha-011b6d448474b780424094e3d908da4417e32a1e`，镜像摘要 `sha256:f9cc47d0ea34d19e7cf09df8c2af1a1cd7346e10aa0ac8cf9e22b824edcdbcf3`，容器于 2026-12-11 07:18 UTC 启动。
- **配置部署**：infra `main` 提交 `204709a6881b8e04866300ca25341fdb2fc321cf` 更新 WebDock2 的 SOPS 镜像 pin 和 txecs 控制台。WebDock2 通过 `scripts/render.sh webdock2` 渲染后，只重建 `quota-monitor`，浏览器 profile、SQLite 和截图卷保持原挂载。txecs 从 `main` 快进后运行 Tencent `apply.sh`；看板文件 SHA256 为 `8416d70ba6132ef188aa64b75f4bc3860600b0a37696c51c714fac2c8abe9244`，与仓库正本一致，权限 `root:www-data 0640`，`nginx -t` 通过且服务 active。
- **采集验收**：WebDock2 `/healthz` 返回 `ok=true`、采集任务存活、CDP 9224/9225 均为 true。上线后自然轮询记录 `codex` capture `12501` 和 `codex_2` capture `12504` 均为 `healthy`。Plus 主账号仍有 5 小时 `80%`、周额度 `82%` 两项；`www.nada.cn` 的 ChatGPT Free 页面识别为 `window=monthly`、剩余 `81%`、已用 `19%`，重置 `2027-01-10T05:18:44.795152+00:00`，卡片仅有月额度指标，周额度字段为空。API 中该记录 `confidence=1.0` 并包含同轮截图链接。
- **验证边界**：以上证明生产采集 API、真实账号页面解析和已部署静态文件版本一致。此次未通过公网未认证页面验证 Authelia 登录后的浏览器视觉体验；也未触发手动采集或更改浏览器休眠设置。

### 2026-12-10 WebDock2 计划重启故障

- **原因**：12 月 9 日 Windows Update 的计划重启走了 WSL 关机流程。旧单元执行 `docker compose down`，在删除 `quota-monitor` 时遇到 WSL 关机超时，容器留下 `Dead / marked for removal` 状态。之后 Compose 启动失败，WebDock2 的配额 API 端口没有监听，txecs 反向代理无法取得数据。整机直接断电通常不会执行这段关机流程，因此此前断电恢复成功与这次故障可以同时成立。
- **部署证据**：GitHub `huozao/webdock` 的 `main` 提交 `9af5fdffc2c5d2879a83e0dc2bbd12959e864f03` 包含第 4 节的宿主机单元修复。WebDock2 上单元文件与该提交按 SHA256 核对一致，systemd 已加载，无待重载变更。12 月 10 日 16:45（UTC+8）的日志记录了 `quota-monitor` 重新创建并启动。接手复核时 `webdock`、`quota-monitor` 均为 `healthy`，项目中没有残留的 `Dead` 容器。采集镜像继续运行 `sha-7069e547a97788159568122d9f0631396c631158`。
- **数据和页面**：WebDock2 本地 `/healthz` 和 txecs 隧道探针均返回 200，CDP 9224、9225 已就绪。通过 txecs 隧道读取真实历史、截图和趋势图，在隔离 Chromium 中用已部署的控制台 HTML 渲染，验证首屏显示主 Codex 的 5 小时及周剩余额度。21:08（UTC+8）的自然采集为 `healthy`。公网入口确认会跳转登录，仍待验证登录后的公网端到端访问及下一次 Windows 计划重启的自愈。
- **当时的采集缺口**：辅 Codex 自本次故障前已出现 `partial`，无可确认的剩余额度数字。两个 X 观察位恢复轮询后持续出现 `schema_changed`，截图报 `X screenshot DOM boundary unavailable`。兼容处理见下节。

### 2026-12-11 X 正文恢复与看板验收

- 2026-12-11 02:19（UTC+8）起，两个观察位均出现帖子链接和整页文字存在、逐帖正文为空的记录。线上 DOM 和逐节点验证发现，X 以外层 `div[role=article]` 表示整帖，正文位于内层 `article[role=none]`。旧判断把这个展示容器当成了另一条帖子，导致正文归属校验失败。识别帖子边界时忽略 `role=none` 和 `role=presentation` 的展示容器，仍保留引用帖自己的边界。
- 正文提取以帖子边界为限，兼容旧标记和语义正文节点。渲染文字为空时，从已识别的正文节点读取文本。引用文字和作者由 `quoted_post` 单独提供，关键词提醒只匹配主帖正文。
- `content_status` 标识 `text`、`media_only` 或 `unreadable`。有未读出正文的帖子时，采集标记为 `partial` 并继续保存同轮截图。已提取并符合条件的主帖仍可触发去重后的提醒。历史空正文在看板提示查看现场或原帖。
- **生产部署**：WebDock2 于 2026-12-11 10:25（UTC+8）启动 `sha-54d60918261a5d4973d8681eac27c917b1ed2a9d`，GHCR 摘要为 `sha256:c73f8afd92d85838279e3f07e133c96784d7c913e6b92a55323655c7056f14a7`，发布运行号为 `48697561409`。infra 以 `8876ed0ce3b33f2219000958498bce65001f7426` 固定镜像，经 `scripts/render.sh webdock2` 渲染配置后只重建采集容器。txecs 看板文件来自 infra `a6c9616`。
- **验收标准**：在 `/v1/quota/history` 核对两轮自然采集的逐帖正文、独立引用与同轮截图。使用线上 HTML 和真实响应在隔离 Chromium 验证看板。纯媒体、缺正文的提示及关键词提醒由本地回归覆盖。
- **生产验收**：10:26 和 10:47（UTC+8）连续两轮自然采集，两路每轮均为 `healthy`，各有 6 条非空主帖正文，分别有 4 条和 1 条独立引用。两轮 4 张 PNG 经 txecs 隧道均返回 200。首轮后的两个标签页均进入了休眠，第二轮覆盖了休眠唤醒。线上看板文件在隔离 Chromium 渲染时逐条显示了正文和引用，也正确显示了历史空正文的提示。纯媒体场景和关键词提醒经本地回归验证。

### 2026-12-10 X 观察位恢复与截图取证

- **当时部署**：生产镜像为 `sha-413c48621bbfa4b7b7eacc919e09eca1d7a6b9ca`，GHCR 摘要为 `sha256:41f6279c51bdc7658858006ecdf1f7a4702171ed351513f68a4072198b8fee50`，GitHub 发布运行号为 `48556631790`。WebDock2 从 infra `main` 提交 `57644afea75774cf34e6c0e81878c89e08b21078` 渲染 SOPS 配置，21:32（UTC+8）仅重建 `quota-monitor`。主 `webdock` 容器没有重启。
- X 可在缺少 `data-testid=tweet`、`tweetText` 和 `time` 的情况下完整显示帖子。采集器兼容旧结构与语义化 `article`，以正文节点和 X 帖子永久链接识别帖子，跳过嵌套引用。时间优先取 `time[datetime]`，否则从永久链接中的 Snowflake 帖子 ID 还原 UTC 时间。告警继续执行时间窗口和帖子 ID 去重。
- 截图与解析状态独立。时间线边界可用时保留裁剪截图，边界缺失或 CDP 裁剪失败时保存当前浏览器视口。只要 PNG 成功落盘，异常记录也通过 `screenshot_url` 展示同一轮现场。页面已关闭或浏览器完全无法截图时，记录错误并省略截图链接。历史缺图仍保持缺图。
- **生产验收**：上线后的首轮自然采集在 21:32–21:33（UTC+8）写入。两个 X 目标均为 `healthy`，各有 6 条帖子。经 txecs 隧道核对 `/v1/quota/latest` 与历史接口，两个同轮 PNG 均返回 200。隔离 Chromium 使用线上 HTML 和真实生产响应，确认两张 X 卡片均显示帖子和截图。
- **接手核验**：优先检查运行镜像与 `/healthz`，再在 `/v1/quota/latest` 和历史接口核对自然采集的状态、帖子与对应截图。异常视口截图已通过本地 Chromium 和回归测试，生产首轮两路均正常，因此此次未在生产触发故障分支。回归入口为 `tests/test_quota_monitor_watch.py` 和 `tests/test_quota_monitor_capture.py`。辅 Codex 的额度缺失仍待单独确认。

### 2026-12-05 多 X 休眠唤醒验收快照

以下为 12 月 5 日的验收证据。

- **生产部署版本**：
  - `ai-quota-monitor` 生产运行镜像：`ghcr.io/huozao/ai-quota-monitor:sha-7069e547a97788159568122d9f0631396c631158`（`healthy`；修复多 X 观察位休眠唤醒死锁，后续纯文档提交不改变运行代码）
  - `infra` `main`：`55e78ce0deccc6408de63aeb305f73cc84c9cb28`（`webdock2` `/home/webdock/infra` 已同步至此提交；`txecs` `/home/ubuntu/infra` 实测为 `82c3716329aed6e02641640652293b7006c1fc0b`，本次仅更新 `webdock2` 加密镜像 pin，未改动 `txecs` 静态页）
- **当时的监控目标拓扑（`/var/lib/webdock/quota_data/control_state.json` 持久化生效）**：
  - **活跃采集目标（4 个）**：`codex`（9224, `ishell168`, `healthy`）、`codex_2`（9225, `www.nada.cn`, `partial` 但截图正常）、`x-thsottiaux`（9224, `@thsottiaux`, `healthy`）、`x-_mohansolo`（9224, `Varun Mohan (AGY)`, `healthy`，通过 `extra_targets` 动态加入）。
  - **已关闭目标（1 个）**：`claude`（`targets.claude = false`，已关闭标签页并从 `/latest`、`/history` 与日报隐藏，SQLite 历史保留；可在管理页一键重新开启）。
  - **浏览器实例（2 个）**：Chrome `#9224` 与 Chrome `#9225` 均在线就绪。
- **近期已确认闭环状态（2026-12-05 实测）**：
  - 针对 `cc65c77` 引入的 X 标签页休眠唤醒失效（详见案例 11 第 5 点），`7069e54` 部署上线后已连续完成两轮采集验证：首轮 `x-thsottiaux`（`id=11394`）与 `x-_mohansolo`（`id=11395`）正常进入 `about:blank#quota-target=x-...` 休眠；第二轮手动触发 `/v1/quota/collect` 后两路均成功唤醒回 `https://x.com/<handle>` 并产出生效截图（`id=11398` / `id=11399`），`/v1/quota/latest` 与截图接口均已恢复正常推文内容展示。
- **管理入口与通知契约**：
  - 看板页面：`https://hydwang.xyz/console/quota/`（含 `🔄 刷新` 与 `⚙️ 开关管理` 按钮）
  - 统一开关管理页：`https://hydwang.xyz/console/quota/api/manage`（支持全局暂停、单目标启停、新增/删除 X 观察位、单浏览器实例上线/下线及立即采集）
  - 通知策略：X 观察位保持 `QUOTA_X_MAX_AGE_HOURS=24` 与关键词 `reset,limit,quota,credit`，24 小时内命中新帖即时推送 `quota.x_post` 中英双语飞书卡并附带对应目标截图；每日 `08:00,13:00,20:00`（`Asia/Singapore`）汇总全部活跃目标发送 `quota.daily_report`。
- **新会话接手快速核验命令（只读）**：
  ```bash
  ssh webdock2 "wsl -d Ubuntu-24.04-WebDock -- bash -lc 'docker inspect quota-monitor --format \"{{.Config.Image}} {{.State.Health.Status}}\" && curl -sS http://127.0.0.1:18002/healthz && echo && cat /var/lib/webdock/quota_data/control_state.json'"
  ssh txecs "git -C /home/ubuntu/infra rev-parse HEAD && sudo stat -c '%A %a %U:%G %n' /usr/local/share/site-entry/console-quota.html"
  ```
