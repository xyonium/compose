# browser-sidecar (v1)

Internal-only HTTP service providing hardened, SSRF-safe real Google Chrome browsing for Firecrawl MCP (the thin `firecrawl_browser` MCP wrapper is integrated separately).

## Architecture

- **Runtime**: Python 3.12 + FastAPI + uvicorn + vanilla Playwright.
- **Browser engine**: Real Google Chrome (`channel="chrome"`, `headless=False`) running under a persistent `Xvfb` display inside the container.
  - Why Chrome + Xvfb instead of bundled Chromium / Patchright / Camoucat?
    - Real Google Chrome avoids headless-shell quirks and matches standard desktop rendering/font metrics with CJK font support.
    - No third-party browser forks or patched automation runtimes are required.
    - There is **no silent fallback** to bundled Chromium: if real Chrome or `DISPLAY` is missing, the sidecar fails clearly with `503 browser_unavailable`.
- **Engine abstraction**: `BrowserEngine` / `BrowserSession` protocols live in `app/browser.py` and share the same `BrowserManager` lifecycle/queue/SSRF proxy layer:
  - `PlaywrightChromeEngine` (`BROWSER_ENGINE=chrome`, default): real Google Chrome (`channel="chrome"`, `headless=False`) under persistent `Xvfb`. Uses `requirements.txt` (`playwright==1.66.1`) and `Dockerfile`.
  - `CamoucatEngine` (`BROWSER_ENGINE=camoucat`, optional separate image): Camoucat (Gecko) via lazy-imported `camoucat.async_api.AsyncCamoucat` (`headless=False`, `window=(1280, 800)`) under persistent `Xvfb`. Uses `requirements.camoucat.txt` (`camoucat==0.5.13`, which pins `playwright<1.63`) and `Dockerfile.camoucat`. Never bundled into the Chrome image.
- **Internal-only**: No host ports are exposed by either image; configure Docker network membership and `shm_size` (e.g., `1gb` or `2gb`) in Compose.

## HTTP API

### `GET /healthz`

Returns service and browser lifecycle status **without** launching Chrome:

```json
{
  "ok": true,
  "engine": "playwright+chrome",
  "browser_version": "131.0.6778.0",
  "state": "ready",
  "display_available": true,
  "browser_available": true,
  "chrome_available": true,
  "proxy_running": true,
  "active_browses": 0,
  "queued_browses": 0,
  "requests_since_launch": 4,
  "total_requests": 12,
  "browser_uptime_s": 85,
  "rss_mb": 268.4,
  "idle_shutdowns": 1,
  "recycles": 0,
  "error": null
}
```

Lifecycle states:

- `uninitialized`: service started, browser has not been launched yet (`ok: true` when proxy/Chrome/display are healthy).
- `launching`: browser startup is in progress (`ok: true`).
- `ready`: browser is connected and accepting requests (`ok: true`).
- `recycling`: drain barrier is active while in-flight requests finish or the browser is shutting down to `idle` (`ok: true`).
- `idle`: browser was intentionally stopped by idle shutdown or recycle and will lazily relaunch on the next request (`ok: true`).
- `disconnected`: browser disconnected unexpectedly or the service is shutting down (`ok: false`).
- `error`: browser launch failed (`ok: false`, details in `error`).

Health telemetry fields:

- `requests_since_launch`: completed/started requests handled by the current browser launch (resets to `0` after stop/idle/recycle).
- `total_requests`: cumulative requests handled since process start.
- `browser_uptime_s`: seconds since the current browser launch, or `null` when no browser is connected.
- `rss_mb`: container/process-tree RSS in MiB (stdlib-only: cgroup v2 `memory.stat` `anon` -> cgroup v1 `memory.stat` `rss` -> cgroup v1 `memory.usage_in_bytes` -> `/proc/<pid>/status` `VmRSS` over self and descendants), or `null` if unavailable.
- `idle_shutdowns`: number of idle shutdowns performed.
- `recycles`: number of post-request recycles performed (request count, age, RSS, or disconnect).
- `browser_available`: whether the selected engine's browser binary is installed and reachable (without downloading). `chrome_available` is retained as a backward-compatible alias equal to `browser_available`.

### `POST /v1/browse`

Strict Pydantic v2 schema (`extra="forbid"`). Additional/unknown properties return HTTP `422`.

Request body:

- `url` (string, required): `http://` or `https://` URL. SSRF/policy violations return HTTP `400`.
- `actions` (array, optional, default `[{"type": "screenshot"}]`, max `10`, max `3` screenshots):
  - Pass `actions: []` for a text-only, no-screenshot browse (still returns `text_excerpt`, `title`, `status`, scroll metrics, and optional `elements`, with `images: []`).
  - `wait`: `{"type": "wait", "ms": 100..15000, "selector": "<css>", "state": "visible"|"attached"|"hidden"}` (requires `ms` or `selector`; `state` defaults to `"visible"`; capped at 15s).
  - `scroll`: `{"type": "scroll", "direction": "down"|"up", "amount": 100..5000, "to": "top"|"bottom", "selector": "<css>"}` (defaults to `direction="down", amount=800`; `to` cannot be combined with `direction`/`amount`).
  - `click`: `{"type": "click", "selector": "<css>", "text": "<str>", "role": "<aria-role>", "name": "<str>", "nth": 0..100}` (requires at least one of `selector`, `text`, or `role`; never uses `force=True`; fails fast on 0 matches or ambiguous multi-match without `nth`, returning candidate count).
  - `press`: `{"type": "press", "key": "Escape"|"PageDown"|"PageUp"|"ArrowDown"|"ArrowUp"|"Tab"|"Home"|"End"}`.
  - `screenshot`: `{"type": "screenshot", "full_page": false, "selector": "<css>", "format": "jpeg"|"png"}` (JPEG quality `80`; retries JPEG quality `60` on oversize; caps `full_page` height at `10000px` with `truncated: true`; cannot combine `full_page: true` with `selector`).
- `viewport` (optional, default `"desktop"`): `"desktop"` (`1280x800`), `"mobile"` (`390x844`), or `{"width": 320..1920, "height": 320..1200}`.
- `timeout_ms` (optional int, default `30000`): values outside `5000..60000` are **rejected** with HTTP `422`. Runtime timeout is further bounded by `BROWSER_TIMEOUT_MS`.
- `include_elements` (optional bool, default `false`): include up to `30` compact visible interactive elements (`role`, `name`, `tag`, safe CSS `selector`, optional `type`/`href`).
- `text_mode` (optional enum, default `"excerpt"`): controls UTF-8-safe truncation budget for `text_excerpt`. `"excerpt"` uses `MAX_TEXT_EXCERPT_BYTES` (default `6144`); `"full"` uses `MAX_TEXT_FULL_BYTES` (default `24576`).

Response fields include `engine_used` (e.g., `"playwright+chrome"`) alongside `ok`, `final_url`, `status`, `title`, `scroll_y`, `scroll_height`, `steps`, `text_excerpt`, `images`, `elements`, `dialogs`, `error_code`, and `error_message`.

Recommended text-recovery pattern from MCP: when `firecrawl_scrape` fails on JS-rendered or blocked pages, callers may explicitly fall back to `firecrawl_browser` with `actions: []` and `text_mode: "full"` to recover visible page text without incurring screenshot payload overhead.

Response status codes:

- `200`: Browse completed (`ok: true`) OR navigation/action partial failure (`ok: false`, with `error_code`, `error_message`, prior `steps`, prior `images`, and best-effort `text_excerpt`).
- `400`: Blocked/invalid URL (`scheme_not_allowed`, `credentials_not_allowed`, `port_not_allowed`, `blocked_host`, `blocked_ip`, `invalid_url`).
- `422`: Schema validation error (extra field, out-of-bounds integer, bad selector engine, >10 actions, >3 screenshots, invalid key/role).
- `503`: Concurrency queue full (`queue_full`) or Chrome unavailable (`browser_unavailable`).
- `500`: Unexpected internal error (generic JSON error; no stack traces or secrets).

## Security Design

1. **URL & Selector Validation (`app/security.py`)**:
   - Allows only `http` and `https`. Rejects embedded credentials, single-label hostnames (`api`, `redis`), internal suffixes (`.local`, `.internal`, `.localhost`, `.home.arpa`, `.localdomain`), obfuscated IP literals (decimal/hex/octal/short IPv4), and ports outside `ALLOWED_PORTS` (default `80,443`).
   - Rejects custom Playwright selector engines (`js=`, `react=`, `text=`, `xpath=`, `css=`, `role=`, `internal:`, `//`, `>>`) and non-standard pseudo-selectors (`:has-text`, `:text`, `:nth-match`, etc.). Runtime CSS locators are explicitly prefixed with `css=`.

2. **In-Container Validating SSRF Proxy (`app/ssrf_proxy.py`)**:
   - Binds strictly to `127.0.0.1` on an OS-assigned ephemeral port. Callers cannot specify a proxy.
   - Chrome launches with `--proxy-server=http://127.0.0.1:<port>` and `--proxy-bypass-list=<-loopback>` (plus `--disable-quic` and `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`).
   - For every `HTTP`, `CONNECT` (HTTPS/WSS), and redirect/subresource request, the proxy validates host/port rules, resolves DNS once, rejects the request if **any** returned IP is non-public (loopback, RFC1918, link-local/cloud metadata, CGNAT `100.64.0.0/10`, ULA, multicast, reserved, documentation, NAT64/6to4/Teredo, IPv4-mapped IPv6), and connects directly to the validated IP literal to prevent DNS rebinding.
   - Non-upgrade HTTP requests force `Connection: close` to eliminate cross-host connection reuse.

3. **Context Hardening & Lifecycle (`app/browser.py`)**:
   - Fresh ephemeral `BrowserContext` per request (no shared cookies/storage).
   - `service_workers="block"`, `accept_downloads=False`, downloads canceled immediately.
   - Context route guard acts as defense-in-depth (aborts `file://`, `chrome://`, `resource://`, `moz-extension://`, `jar:`, `ftp://`, disallowed `http(s)` targets, and non-`http(s)`/`about:` top-level navigations).
   - JS dialogs are auto-dismissed and recorded (bounded).
   - At most `1` popup page is permitted; extra popups are closed immediately, and all popups/contexts are closed in a timeout-guarded `finally`.
   - Navigation uses `domcontentloaded` + bounded `load` wait (never `networkidle`).
   - Concurrency is capped by `MAX_CONCURRENT_BROWSES` and `MAX_QUEUE_DEPTH`.
   - **Lifecycle management**:
     - A background idle-shutdown watcher starts in FastAPI lifespan regardless of `warm_start` and is cancelled cleanly on shutdown. When the browser has been idle for `IDLE_SHUTDOWN_SECONDS` with zero active and zero waiting requests (rechecked under the lifecycle lock), it stops the browser to state `idle` (`ok: true`) and increments `idle_shutdowns`. The next request lazily relaunches Chrome.
     - After each request finishes, recycle triggers are checked: `requests_since_launch >= MAX_REQUESTS_PER_LAUNCH`, browser age `>= MAX_BROWSER_AGE_SECONDS`, container RSS `>= BROWSER_MAX_RSS_MB` (when measurable), or unexpected disconnect. When triggered, a drain barrier prevents new/queued requests from starting while in-flight requests finish. Once `active_browses == 0`, the browser stops to `idle` (no eager relaunch), `recycles` increments, and queued waiters wake up to relaunch Chrome lazily.
     - On `open_session()` failure, the browser is only stopped/restarted under the lifecycle lock if it is genuinely disconnected; transient failures while connected do not kill sibling active contexts.
     - `PlaywrightChromeEngine.stop()` logs a warning on `browser.close()` timeout/error and still calls `playwright.stop()` to avoid leaking the driver process.
     - Setting any lifecycle threshold env var to `0` disables that trigger.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `3200` | Listen port inside the container |
| `MAX_CONCURRENT_BROWSES` | `2` | Maximum simultaneous browse sessions |
| `MAX_QUEUE_DEPTH` | `4` | Maximum queued requests before `503 queue_full` |
| `ALLOWED_PORTS` | `80,443` | Comma-separated destination TCP ports |
| `BROWSER_TIMEOUT_MS` | `60000` | Server-side hard ceiling for request timeout |
| `MAX_SCREENSHOTS` | `3` | Maximum screenshots per request |
| `MAX_IMAGE_BYTES` | `1500000` | Maximum bytes per screenshot |
| `MAX_TOTAL_IMAGE_BYTES` | `4000000` | Maximum total screenshot bytes per request |
| `MAX_FULL_PAGE_HEIGHT` | `10000` | Height cap (px) for `full_page` screenshots |
| `MAX_TEXT_EXCERPT_BYTES` | `6144` | Max UTF-8 bytes for `text_excerpt` when `text_mode="excerpt"` |
| `MAX_TEXT_FULL_BYTES` | `24576` | Max UTF-8 bytes for `text_excerpt` when `text_mode="full"` (range `6144..65536`) |
| `MAX_ELEMENTS` | `30` | Max interactive elements returned when `include_elements=true` |
| `CHROME_NO_SANDBOX` | `true` | Pass `--no-sandbox` / `--disable-setuid-sandbox` for container isolation |
| `BROWSER_ENGINE` | `chrome` | Browser engine selection (`chrome` or `camoucat`; unknown values fail startup). `camoucat` requires the separate Camoucat image (`Dockerfile.camoucat`) |
| `IDLE_SHUTDOWN_SECONDS` | `300` (`180` in `Dockerfile.camoucat`) | Stop idle browser to `idle` after this many seconds (`0` disables; range `0..86400`) |
| `MAX_REQUESTS_PER_LAUNCH` | `150` | Recycle browser to `idle` after this many requests (`0` disables; range `0..100000`) |
| `MAX_BROWSER_AGE_SECONDS` | `3600` | Recycle browser to `idle` after this uptime in seconds (`0` disables; range `0..604800`) |
| `BROWSER_MAX_RSS_MB` | `1400` | Recycle browser to `idle` when measured RSS reaches this MiB threshold (`0` disables; range `0..100000`) |
| `DISPLAY` | `:99` | X11 display started by `entrypoint.sh` |
| `XVFB_SCREEN` | `1280x800x24` | Xvfb virtual screen geometry |

## Docker Build

Default Chrome sidecar image:

```bash
docker build -t firecrawl-browser-sidecar ./browser-sidecar
```

Separate Camoucat sidecar image (`camoucat==0.5.13` requires `playwright<1.63`, incompatible with the Chrome image's `playwright==1.66.1`):

```bash
docker build -f browser-sidecar/Dockerfile.camoucat -t firecrawl-browser-sidecar-camoucat ./browser-sidecar
```

Both images run as non-root user `browser` under `tini` + `entrypoint.sh` (persistent Xvfb + uvicorn). Mount appropriate `shm_size` (e.g., `1gb`) when deploying via Compose.

### Camoucat Engine Hardening & Notes

- **Lazy import**: `app/camoucat_engine.py` imports `camoucat` only inside `detect_camoucat_binary()` and `start()`, so the default Chrome venv/image never requires `camoucat`.
- **No geoip / no telemetry**: `Dockerfile.camoucat` installs `camoucat==0.5.13` without the `geoip` extra and sets `CAMOUCAT_TELEMETRY=0` / `DO_NOT_TRACK=1`. Launch options explicitly pass `geoip=False` and `telemetry=False`.
- **Gecko SSRF hardening**: Launches with `proxy={"server": proxy_url}`, `block_webrtc=True`, `headless=False` (persistent Xvfb `DISPLAY=:99`), `window=(1280, 800)`, and `firefox_user_prefs` forcing localhost/internal proxy routing (`network.proxy.allow_hijacking_localhost=true`, `network.proxy.no_proxies_on=""`, `network.proxy.socks_remote_dns=true`), disabling DoH (`network.trr.mode=5`), HTTP/3 (`network.http.http3.enable=false`), WebRTC/host ICE (`media.peerconnection.enabled=false` + `ice.proxy_only`/`proxy_only_if_behind_proxy`/`no_host`/`default_address_only`), and prefetch/speculative connections. Route guard also blocks `resource`, `moz-extension`, and `jar`.
- **Fingerprint consistency**: `open_session()` reuses `PlaywrightSession` verbatim with a fresh `BrowserContext` per request and does **not** override `user_agent` or `locale`.
- **Non-root browser cache**: `Dockerfile.camoucat` sets `HOME=/home/browser` and `XDG_CACHE_HOME=/home/browser/.cache` and runs `camoucat fetch` as user `browser`.
- **Recommended idle timeout**: `Dockerfile.camoucat` defaults `IDLE_SHUTDOWN_SECONDS=180` (vs `300` for Chrome); all other lifecycle triggers (request count, age, RSS, drain barrier) are shared via `BrowserManager`.
- **Image size risk**: `Dockerfile.camoucat` builds on `mcr.microsoft.com/playwright/python:v1.66.1-noble`, which bundles Chromium/Firefox/WebKit and yields a large image (~6 GB+). Slimming to a dedicated Python base with only Camoucat's OS libs is a future optimization.

## Testing

Unit and contract tests (no Chrome or Camoucat required):

```bash
/tmp/browser-sidecar-venv/bin/python -m pytest browser-sidecar/tests -q
```

Real Chrome integration tests (requires real Google Chrome and an active `DISPLAY`/Xvfb):

```bash
RUN_BROWSER_TESTS=1 /tmp/browser-sidecar-venv/bin/python -m pytest browser-sidecar/tests -q
```

Real Camoucat integration tests (inside the Camoucat image/venv with active `DISPLAY`/Xvfb):

```bash
RUN_BROWSER_TESTS=1 BROWSER_ENGINE=camoucat python3 -m pytest tests/test_integration.py -q
```

## Limitations (v1)

- Main frame only (no iframe targeting).
- No arbitrary JavaScript evaluation action.
- No file uploads or file downloads (downloads are canceled).
- No cookie/session persistence across requests.
- No typing/form fill action in v1 (`wait`, `scroll`, `click`, `press`, `screenshot` only).
- No fallback to bundled Chromium if real Google Chrome is unavailable.
