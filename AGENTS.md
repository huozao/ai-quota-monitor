# AI Quota Monitor

Public, self-hosted quota collector for already authenticated Codex, Claude, Gemini,
and Antigravity pages, with local evidence storage and a FastAPI read API. This file
also applies to standalone clones; a private parent workspace is not required for local work.

## Entry points

- [README.md](README.md): purpose, security boundary, retention, and local setup.
- [docs/deployment-webdock2.md](docs/deployment-webdock2.md): webdock2 host topology, multi-account config, and recovery runbook. Start with Section 9 for the dated production handoff and outstanding checks.
- `quota_monitor/core.py`: 5-hour, weekly, monthly, Gemini, and Antigravity (`agy`) reset parsing, normalization (English & Chinese), event deduplication, account/group resolution, and watch filters.
- `quota_monitor/browser.py`: Chrome CDP instance lifecycle management (start, stop/offline, lazy `about:blank` startup when `ATTACH_ENABLED` + hibernate are active, profile preparation, tab cleanup).
- `quota_monitor/translate.py`: watch post Chinese translation via Google Translate with cache and proxy.
- `quota_monitor/chart.py`: single-provider and per-account multi-series remaining limit trend chart generation (Pillow) with reset jump detection.
- `quota_monitor/app.py`: API, quota parsing and card models (`account_groups` & `/v1/quota/groups/{group_id}/trend.png`), X reset time notes (Singapore), notification delivery log (`notifications` table & `/v1/quota/notifications`), collection lifecycle, unified control endpoints, capture evidence, storage, and retention.
- `quota_monitor/manage.html`: built-in unified switch management UI (`/manage`, `/v1/quota/manage`).
- `tests/`: parser, capture, control, Gemini/AGY/group, retention, watch, and translation regression tests.
- `docker-compose.yml`, `Dockerfile`, `docker/quota-entrypoint.sh`: generic runtime examples.

## Boundaries

- Login remains manual. Do not perform account actions, change authentication,
  trigger real collection/notifications, or start a deployment as part of a local test.
  Such actions require authorization within the user's task.
- Never commit credentials, actual browser profiles, captures, screenshots,
  databases, logs, production configuration, or private host/network details.
  Keep deployment-specific routing and authentication in the operator's private repository.
- Preserve existing capture evidence and retention contracts. Consume normalized
  reset timestamps; do not guess absolute times from display strings downstream.
- Do not commit, push, merge, create PRs, publish images, deploy, or modify remote
  resources without explicit authorization. Preserve unrelated worktree changes.

## Core delivery principle & deployment SSOT

- **GitHub as the sole source of truth (SSOT)**:
  Any modification, parser enhancement, or bugfix must be locally verified via the test suite (`pytest`, `compileall`, `git diff --check`), then committed and pushed to GitHub. Runtime logic must always be executed directly from verified GitHub source code. Live hot-patching or manual file modifications on deployment hosts are strictly prohibited.
- **Containerized deployment (GitOps)**:
  Production environments must strictly run immutable container images built from GitHub source (e.g. `ghcr.io/huozao/ai-quota-monitor:sha-<commit>`). Configuration changes and image version pins are managed exclusively via GitOps (e.g. SOPS-encrypted environments in `infra` repo deployed via `render.sh`), ensuring zero host drift and reliable disaster recovery.
- **The web console is not in this repo**: the dashboard page (`console-quota.html`)
  and the image pin both live in the operator's `infra` repo. A change that is visible
  in the web page is delivered only when it is merged into infra **main**. Changes that
  sit on a branch get reverted by the next apply from main. When the web page and Feishu
  disagree, compare the live page with infra main before suspecting this API.
  See Case 8 in [docs/deployment-webdock2.md](docs/deployment-webdock2.md).
- **X watch translation resilience**:
  X post translations (`quota_monitor/translate.py`) use an in-memory positive-only LRU cache (`OrderedDict`) protected by an event-loop-safe concurrency semaphore (max 2) and double-checked caching. Never cache negative/None results upon network error or timeouts, ensuring subsequent polling cycles can self-heal. Old translations are inherited across healthy capture cycles in `quota_monitor/app.py` to prevent redundant network requests.
  See Case 10 in [docs/deployment-webdock2.md](docs/deployment-webdock2.md).
- **Unified control plane & multi-X watch**:
  Runtime target/browser toggles and dynamic X watch targets persist in `DATA_DIR/control_state.json`, exposed under `/v1/quota/*` (matching `/console/quota/api/*`) and `/manage`. Multi-X targets isolate tabs by handle URL boundary and wake the collector loop thread-safely via `_trigger_wake()`.
  See Case 11 and Section 9 in [docs/deployment-webdock2.md](docs/deployment-webdock2.md).
- **Gemini Web vs. Antigravity separate pools & per-account grouping**:
  Under personal Google AI Pro, consumer Gemini Web (`https://gemini.google.com/usage`, `kind: "gemini"`) and Google Antigravity (`https://antigravity.google.com/remote?settingsOpen=true&settingsScreen=Usage`, `kind: "agy"`) have **separate quota pools and reset clocks**; `agy` itself has two independent pools (`Gemini Models` and `Claude and GPT models`). Both are kept alongside Codex under `"group"` in `QUOTA_ACCOUNTS`, aggregated into `account_groups` in `/latest` and `/history`, rendered as one card per account in `infra`'s `console-quota.html` with color-matched dots (`SERIES_COLORS` in `app.py`) and a multi-series chart at `/v1/quota/groups/{group_id}/trend.png`.
- **Lazy Chrome startup guardrail (16 GB host OOM prevention)**:
  When `ATTACH_ENABLED` exists and `QUOTA_PAGE_HIBERNATE=true` (`QUOTA_LAZY_STARTUP=true` by default), `quota_monitor/browser.py` starts each Chrome instance with `about:blank` only; `_run()` reuses the bare blank tab and wakes targets **serially** (at most one active SPA at any instant, hibernating immediately after capture). First-time manual login (no `ATTACH_ENABLED`) still opens target startup URLs normally. See Case 12 and Section 9 in [docs/deployment-webdock2.md](docs/deployment-webdock2.md).

## Local verification

Use a Python environment with `requirements.txt` and `pytest` installed:

```bash
python -m pytest -q
python -m compileall -q quota_monitor
git diff --check
```

Start with the affected tests. For documentation-only changes, check paths, links,
and commands without launching the collector or a browser.

When behavior, API fields, evidence, or verification changes, update the affected
existing documentation and navigation in the same change. Add only the documentation
a new feature needs; do not create records for unaffected areas. Date historical
observations and label unverified outcomes; local tests do not prove live capture
or notification delivery.
