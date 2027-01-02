# AI Quota Monitor

Self-hosted Codex, Claude, and Gemini subscription-quota monitor. It reads the already
authenticated browser pages through a local CDP connection, stores raw page
text plus screenshots as evidence, and exposes a small FastAPI read API.

For code entry points, local tests, and contribution boundaries, see
[AGENTS.md](AGENTS.md). [CLAUDE.md](CLAUDE.md) is a compatibility entry to the same rules.
For production host deployment topology, multi-account setup, and recovery runbooks, see
[docs/deployment-webdock2.md](docs/deployment-webdock2.md).

## Security boundary

Login is manual through the local noVNC endpoint. The monitor does not log in,
send account actions, or use provider API tokens. Keep the browser profile,
SQLite database, screenshots, logs, and notification tokens on the host; they
are intentionally excluded from Git.

## Watch position

Besides the quota pages the monitor can watch one or more public X timelines
(`QUOTA_X_ACCOUNT` / `QUOTA_X_ACCOUNTS`, comma-separated e.g. `thsottiaux,_mohansolo`; empty disables it;
additional handles can also be added dynamically via `POST /v1/quota/targets/x` or `/v1/quota/manage`)
where upcoming resets are announced early.
Posts are stored with the same retention as captures; only posts that match
`QUOTA_X_KEYWORDS` and are newer than `QUOTA_X_MAX_AGE_HOURS` raise a notification,
deduplicated by post id so a restart never re-sends one.

### Translation for watch posts

Posts captured from the watch timeline are automatically translated to Chinese using
`quota_monitor/translate.py` (via `translate.googleapis.com` through `CHROME_PROXY_SERVER`,
with an in-memory positive-only LRU cache of 256 items, 10-second timeout, max-concurrency 2 protection,
and cross-cycle translation inheritance to avoid redundant requests).
In both Feishu notification cards and the web console (`https://hydwang.xyz/console/quota/`),
posts display the original English text as the primary content, followed by the Chinese translation
in subtle light grey small text (`<font color='grey'>` in Feishu markdown, `color: var(--muted); font-size: .82rem` in HTML).


For explicit reset announcements such as `Reset lands by 8pm PST`,
`Reset landing tomorrow by 4pm PST`, or cross-sentence follow-ups like
`Plus reset ... Tomorrow there is another one ... Lands by 4pm PST`,
`quota_monitor/app.py` adds a Singapore time note to the web card translation
and Feishu alerts and reports. Same-sentence matching (`reset` / `resets` /
`resetting` followed by a single explicit time) takes precedence; if unmatched,
a guarded cross-sentence fallback matches a single nearby continuation time
sentence (e.g. `Lands by 4pm PST` / `By 4pm PST`) and inherits `today` /
`tomorrow` from the preceding sentence when needed. Supports `PT` / `PST` /
`PDT` / `Pacific (Time)`, `ET` / `EST` / `EDT` / `Eastern (Time)`, and `UTC` /
`GMT`. `PT` and `ET` follow US daylight saving rules while fixed abbreviations
use fixed offsets. The date defaults to the original posting date in the source
timezone unless the announcement says `tomorrow` (posts with explicit
weekdays/calendar dates, non-reset events, or multiple reset times are
conservatively skipped). Quoted posts use their own date. Raw posts and cached
translations remain unchanged. See `tests/test_watch_sgt.py`.

## Usage limit resets

For Codex (ChatGPT), the collector parses the "Usage limit resets" section in
addition to short-term (5h) and weekly usage limits. It captures:
- `resets_available`: number of available manual resets (highlighted in Feishu notifications when > 0).
- `resets_expires_at` / `resets_expires_at_iso`: expiration date and normalized UTC timestamp.
- `resets_type`: reset policy string (e.g. `Full reset (Weekly + 5 hr)`).

When new resets are granted or the expiration date changes, a `quota.limit_reset`
event is triggered and deduplicated in SQLite (`quota:limit_reset:<provider>:<count>:<expires_at>`).
In daily report cards, manual resets and credits are rendered as compact notation
footnotes below the metrics grid, keeping provider title headers (`֎ Codex`, `✴️ Claude`, `∩ AGY`)
clean, symmetrical, and uncluttered.

## Codex plan allowance windows

Codex usage pages can expose different plan windows. The collector supports the
5-hour and weekly windows shown on Plus plans, and the monthly usage window shown
on Free plans. Monthly captures use `monthly_remaining`, `monthly_used_percent`,
`monthly_reset_at`, and normalized `monthly_reset_at_iso`; `/latest` and `/history`
publish the same values and add a `monthly` entry to `card.metrics`. A Free-plan
page with only a monthly window is considered healthy when that percentage parses.

Manual `resets_available` remains a separate feature: it counts banked reset
actions and is not the recurring monthly allowance. Monthly-only accounts do not
show empty 5-hour or weekly metric placeholders. The console renders the metric
from `card.metrics` and uses the public monthly fields as its legacy fallback.

## Weekly limit trends and notification cards

The monitor tracks quota progression over a 7-day rolling window:
- **Remaining Curve**: Displays the latest account window (weekly or monthly) declining from 100% downward, with reset jump markers when quotas return to 100%.
- **Render Engine**: Generated via Pillow (`quota_monitor/chart.py`) using 2x Retina supersampling downsampled with Lanczos filtering, dark theme (`#0b1220`), and CJK font support.
- **Endpoints**: Accessible at `/v1/quota/providers/{provider}/trend.png` and `/console/quota/api/providers/{provider}/trend.png`.
- **Card ViewModel**: `build_quota_card` embeds `trend_url` alongside `screenshot_url`, ensuring the web console and notification channels share a unified model. Redundant "额度充足" labels are omitted when 5h quota is at 100%.
- **Dual Collapsible Panels**: In Feishu daily report cards, visual evidence is organized into two collapsible panels (`collapsible_panel`, default collapsed):
  1. `📈 点击展开额度趋势图 (N 张)`
  2. `🖥️ 点击展开页面现场截图 (N 张)`
  This keeps message cards compact while allowing one-click expansion and native high-resolution image preview.
- **Consistent Ordering**: Accounts are strictly ordered as Codex primary (`codex`) → Codex secondary (`codex_2`) → Claude (`claude`) → X watch (`x-thsottiaux`) across report text, trend charts, screenshots, and web console tabs.

## Gemini & Antigravity quota monitoring and account grouping

The collector supports both consumer Google Gemini (`https://gemini.google.com/usage`, Chinese and
English layouts) and Google Antigravity Web (`https://antigravity.google.com/remote?settingsOpen=true&settingsScreen=Usage`,
tracking both `Gemini Models` and `Claude and GPT models` 5-hour/weekly quotas):

- Configure via `QUOTA_GEMINI_ACCOUNTS` / `QUOTA_AGY_ACCOUNTS` or `QUOTA_ACCOUNTS` JSON entries.
  Multiple services under the same Google/OpenAI identity can share an existing Chrome CDP port
  (e.g. `9225`) with isolated tabs and sleep anchors (`about:blank#quota-target=<id>`).
- Optional `"group"` fields in `QUOTA_ACCOUNTS` aggregate multiple quota providers belonging to the
  same account into a single `account_groups` entry in `/v1/quota/latest` and `/v1/quota/history`,
  backed by a multi-color combined trend chart at `/v1/quota/groups/{group_id}/trend.png` (also
  reused in Feishu daily reports).

## Multi-account support

To monitor multiple Codex accounts within the same container, configure `QUOTA_CODEX_ACCOUNTS`
in your `.env` (using usernames or email addresses):

```bash
QUOTA_CODEX_ACCOUNTS="codex:9224:alice,codex_2:9225:bob@example.com"
```

Labels in report cards and alerts will display the username or email prefix in brackets
(e.g. `֎ Codex (alice)` and `֎ Codex (bob)`).

- **Session Isolation**: Each account runs in a separate Chrome window with an isolated
  profile directory (`/app/quota_browser_data` for port 9224, `/app/quota_browser_data/account_<port>`
  for additional ports) and a distinct CDP remote debugging port.
- **Manual Login**: In noVNC (`:6082`), windows are laid out side-by-side (`680x768`),
  allowing straightforward manual authentication for each account without session crosstalk.
- **Unified Reporting**: Captures are recorded under their respective provider keys, deduplicated
  independently, and aggregated into a single consolidated daily report card with distinct labels.
- **Health Verification**: `/healthz` monitors all enabled CDP endpoints and reports individual
  port health in `browser_cdp_ports` (intentionally offlined ports are listed in `disabled_browser_ports`).

## Unified switches & browser offline control

Every account/feature target (`codex`, `codex_2`, `claude`, `x-<account>`) and every Chrome browser
instance (`9224`, `9225`, ...) can be independently enabled, disabled, or taken offline:

- **Environment defaults**:
  - `QUOTA_CLAUDE_ENABLED=false`, `QUOTA_CODEX_ENABLED=false`, `QUOTA_X_ENABLED=false` disable platforms by type.
  - `QUOTA_DISABLED_TARGETS="claude,x-thsottiaux"` and `QUOTA_DISABLED_BROWSERS="9225"` disable specific IDs or Chrome ports.
  - `QUOTA_ACCOUNTS` JSON entries also support `"enabled": false`.
- **Runtime control plane & UI** (persisted in `DATA_DIR/control_state.json`):
  - Web UI: `GET /manage` or `GET /v1/quota/manage` (reachable behind SSO via `/console/quota/api/manage` when proxied).
  - Status & reset: `GET /v1/quota/control`, `POST /v1/quota/control/reset`.
  - Per-target toggle: `POST /v1/quota/targets/{target_id}/enable|disable` (immediately closes disabled target tabs and hides them from `/v1/quota/latest`, `/v1/quota/history`, and daily reports while retaining SQLite history).
  - Per-browser toggle: `POST /v1/quota/browsers/{port}/enable|disable` (gracefully stops or starts the Chrome process for that CDP port and updates `/healthz`).
  - Global attach toggle: `POST /v1/quota/monitor/enable|disable` (aliases of `/v1/monitor/enable|disable`).

## Retention

`QUOTA_RETENTION_DAYS` defaults to 7. After each capture, expired capture rows,
their screenshots, and expired notification logs are removed. The retention
setting limits history data; the browser profile is separate and is not pruned.

## Notification log

Every outbound notification attempt in `_notify()` is persisted to the
`notifications` table in SQLite (`sent`, `failed`, or `skipped` when
`NOTIFY_ENDPOINT` / `NOTIFY_SOURCE_TOKEN` are unset) and emitted as a concise
structured log line. Stored payloads preserve the rendered card metadata and
text segments (including Singapore reset time notes) while stripping screenshot
`png_base64` blobs and never storing tokens or endpoint URLs. Query recent logs
via `GET /v1/quota/notifications` (optional `limit`, `event`, and `status`
filters). See `tests/test_notifications.py`.

## Runtime health and recovery

The entrypoint removes stale Xvfb `:101` lock/socket files only when their
recorded PID is absent or a zombie, then waits for the newly started Xvfb
process and socket together. This protects the browser profile while allowing
the container to recover after an unclean stop. `/healthz` also checks the
dedicated Chrome CDP endpoint on `9224`; a dead browser returns HTTP `503`
instead of reporting a false healthy container.

The health check does not prove login, page parsing, notification delivery, or
Feishu receipt. Verify those separately with the capture database and
`notify_deliveries` in the private deployment runbook.

### Browser tab invariant

The collector enforces a strict single-tab invariant per target provider.
`_page_matches` matches both platform domains and settings routes (e.g. `codex`
and `chatgpt.com` for Codex; `claude.ai` for Claude; `x.com` for X).

During each collection cycle, if session restore or startup arguments produce
multiple matching tabs for a provider, the collector automatically reuses the
first matching page and closes all redundant duplicates (`await dup.close()`).
This was verified on webdock2 on 2026-09-24: multiple duplicate tabs on port 9225
were automatically cleaned up to a single active page without disrupting the user session.
Furthermore, any unclaimed orphan pages (e.g. tabs recreated by crash restore or user interactions)
are automatically closed after each cycle, ensuring an exact 1:1 mapping between targets and tabs.
Startup scripts also sanitize `exit_type` in `Preferences` and supply `--hide-crash-restore-bubble`
to suppress crash restore prompts.

### Notification constraints

The internal notification service enforces a strict schema limit of at most 3
items in `tags`. In multi-account setups, `quota_monitor/app.py` automatically
caps `tags` to the first 3 items (`tags[:3]`) to ensure daily report delivery
is never rejected with HTTP 422.

### Memory footprint and process hygiene

Automated scraping of complex single-page applications (SPAs) over prolonged periods
can lead to significant renderer memory bloat and zombie process buildup:

1. **Chrome Resource Constraints**: Browser instances are launched with `--mute-audio`,
   `--disable-audio-output`, `--js-flags=--max-old-space-size=512`, and
   `--disable-features=OmniboxPopupAimWebUI,OptimizationHints,MediaRouter,Translate`.
   This disables unneeded background services (e.g. audio mojom, internal omnibox WebUIs)
   and sets a firm V8 heap ceiling while preserving standard site-per-process isolation.
2. **Active Post-Capture Memory Purge**: After each collection cycle, `_purge_page_memory` sends
   `HeapProfiler.collectGarbage` and `Memory.forciblyPurgeJavaScriptMemory` via CDP to flush
   fragmented heap memory and unused layout resources from long-lived SPA tabs.
3. **Child Subreaper Hygiene**: `app.py` registers the main process as a child subreaper via
   `prctl(PR_SET_CHILD_SUBREAPER)` and reaps orphaned child processes (such as Chrome `cat` wrappers)
   between cycles via `reap_zombies()` without installing raw `SIGCHLD` handlers that would corrupt
   Python asyncio child watchers.
4. **Collector Task & Stall Healthz Detection**: `/healthz` verifies not only CDP socket availability,
   but also background collection task (`_task`) vitality and heartbeat progress. If the collection loop
   crashes or stalls beyond the maximum poll window, `/healthz` responds with HTTP 503 to trigger container
   healthcheck self-healing.
4. **Lightweight Page Hibernation (`QUOTA_PAGE_HIBERNATE`)**: Enabled by default (`true`).
   After each successful capture, tabs navigate to `about:blank#quota-target=<id>` and display
   a minimal dark placeholder card before flushing GC. This unloads heavy React SPAs and background
   WebSockets, shrinking renderer RSS from ~200MB down to ~20MB while preserving cookies, session
   storage, and TLS fingerprints to avoid Cloudflare Turnstile blocks on subsequent wakes.
   If authentication fails (`auth_required` / `blocked`), the page remains intact on the login screen
   to allow manual re-authentication via noVNC.

### Host Topology & Integration

- **Collector & API Host (`webdock2`)**:
  - Runs the `quota-monitor` Docker container (internal port 8001 -> host port 18002).
  - Manages isolated Chrome instances per account (CDP 9224 for primary `codex`, 9225 for `codex_2`).
  - Renders weekly quota remaining trend charts on the fly via Pillow (`quota_monitor/chart.py`) and serves `/v1/quota/providers/{provider}/trend.png`.
  - Dispatches scheduled and on-demand daily reports to the notification hub (`NOTIFY_ENDPOINT`, e.g. `http://host.docker.internal:18020/v1/internal/notify/send`).
- **Edge & Notification Hub (`txecs`)**:
  - Serves the web console at `https://hydwang.xyz/console/quota/` (managed by `infra/roles/server/tencent/files/console-quota.html`), proxying `/console/quota/api/*` to `webdock2:18002` via SSH tunnel.
  - Runs the notify center backend (`business-cn-backend-api-1`), handling Feishu image uploads and rendering the Card 2.0 dual collapsible panels for `quota.daily_report` events.

## Run locally

```bash
cp .env.example .env
docker compose up -d --build
```

Complete provider login in noVNC, then create `ATTACH_ENABLED` inside the data
directory. Put any reverse proxy, SSO, and notification routing in a private
deployment repository.

This repository contains code and deployment examples only. Never commit real
credentials, browser data, screenshots, SQLite files, or production config.
