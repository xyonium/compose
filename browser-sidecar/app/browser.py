"""Browser engine abstraction, hardened Playwright+Chrome engine, and lifecycle manager."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from app.config import Settings
from app.elements import EXTRACT_ELEMENTS_JS, compact_elements, truncate_utf8
from app.schemas import (
    BrowseRequest,
    BrowseResponse,
    ClickAction,
    HealthResponse,
    ImageResult,
    PressAction,
    ScreenshotAction,
    ScrollAction,
    StepResult,
    WaitAction,
)
from app.security import SecurityError, validate_url

logger = logging.getLogger("browser_sidecar.browser")

_CHROME_CANDIDATE_PATHS = (
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)
_BLOCKED_NON_HTTP_SCHEMES = frozenset(
    {
        "file",
        "chrome",
        "chrome-extension",
        "chrome-search",
        "chrome-untrusted",
        "devtools",
        "view-source",
        "ftp",
        "filesystem",
    }
)
_MAX_DIALOGS = 5
_MAX_DIALOG_CHARS = 200
_MAX_POPUPS = 1


class BrowserUnavailableError(RuntimeError):
    """Raised when real Google Chrome cannot be launched or is unavailable."""


class QueueFullError(RuntimeError):
    """Raised when concurrency semaphore + bounded queue are saturated."""


class StepExecutionError(RuntimeError):
    """Structured error for navigation or action execution failure."""

    def __init__(self, code: str, message: str, *, candidates: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.candidates = candidates


class BrowserSession(Protocol):
    async def navigate(self, url: str, timeout_ms: int) -> dict[str, Any]: ...
    async def execute_wait(self, action: WaitAction, timeout_ms: int) -> None: ...
    async def execute_scroll(self, action: ScrollAction, timeout_ms: int) -> tuple[int, int]: ...
    async def execute_click(self, action: ClickAction, timeout_ms: int) -> None: ...
    async def execute_press(self, action: PressAction, timeout_ms: int) -> None: ...
    async def execute_screenshot(
        self,
        action: ScreenshotAction,
        index: int,
        timeout_ms: int,
        remaining_total_bytes: int,
    ) -> tuple[ImageResult, int]: ...
    async def snapshot(
        self,
        include_elements: bool,
        timeout_ms: int,
        max_text_bytes: int | None = None,
    ) -> dict[str, Any]: ...
    async def close(self, timeout_s: float = 5.0) -> None: ...


class BrowserEngine(Protocol):
    engine_name: str
    browser_version: str | None

    def chrome_available(self) -> bool: ...
    def display_available(self) -> bool: ...
    def is_connected(self) -> bool: ...
    async def start(self, proxy_url: str) -> None: ...
    async def stop(self) -> None: ...
    async def open_session(self, viewport: tuple[int, int]) -> BrowserSession: ...


def detect_chrome_binary() -> str | None:
    for path in _CHROME_CANDIDATE_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    return found


def detect_display_available(display: str | None = None) -> bool:
    disp = display if display is not None else os.getenv("DISPLAY")
    if not disp:
        return False
    # Typical X11 display ":99" or ":99.0" -> verify socket exists when local.
    if disp.startswith(":"):
        num_part = disp[1:].split(".", 1)[0]
        if num_part.isdigit():
            sock_path = f"/tmp/.X11-unix/X{num_part}"
            if os.path.exists(sock_path):
                return True
            return False
    return True


def _remaining_ms(deadline: float) -> int:
    return max(0, int((deadline - time.monotonic()) * 1000))


def _sanitize_error_message(exc: Exception, fallback: str) -> str:
    msg = str(exc).strip().splitlines()[0] if str(exc).strip() else fallback
    # Strip internal proxy URLs/ports if Playwright leaked them into error text.
    if "127.0.0.1:" in msg:
        return fallback
    return msg[:240]


class PlaywrightSession:
    """Per-request hardened BrowserContext wrapper."""

    def __init__(
        self,
        context: Any,
        page: Any,
        settings: Settings,
        viewport: tuple[int, int],
    ) -> None:
        self._context = context
        self._page = page
        self._settings = settings
        self._viewport = viewport
        self._dialogs: list[str] = []
        self._popups: list[Any] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._install_handlers()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _install_handlers(self) -> None:
        def on_dialog(dialog: Any) -> None:
            msg = f"{getattr(dialog, 'type', 'dialog')}: {getattr(dialog, 'message', '')}"
            if len(self._dialogs) < _MAX_DIALOGS:
                self._dialogs.append(msg[:_MAX_DIALOG_CHARS])
            self._spawn(self._safe_dismiss(dialog))

        def on_download(download: Any) -> None:
            if len(self._dialogs) < _MAX_DIALOGS:
                self._dialogs.append("download: canceled")
            self._spawn(self._safe_cancel_download(download))

        def on_page(new_page: Any) -> None:
            if new_page is self._page:
                return
            if len(self._popups) >= _MAX_POPUPS:
                self._spawn(self._safe_close_page(new_page))
                return
            self._popups.append(new_page)
            new_page.on("dialog", on_dialog)
            new_page.on("download", on_download)

        self._page.on("dialog", on_dialog)
        self._page.on("download", on_download)
        self._context.on("page", on_page)

    @staticmethod
    async def _safe_dismiss(dialog: Any) -> None:
        try:
            await dialog.dismiss()
        except Exception:
            pass

    @staticmethod
    async def _safe_cancel_download(download: Any) -> None:
        try:
            await download.cancel()
        except Exception:
            pass

    @staticmethod
    async def _safe_close_page(page: Any) -> None:
        try:
            await page.close()
        except Exception:
            pass

    async def install_route_guard(self) -> None:
        allowed_ports = self._settings.allowed_ports

        async def handle_route(route: Any) -> None:
            req = route.request
            url = req.url or ""
            scheme = urlsplit(url).scheme.lower()
            if scheme in _BLOCKED_NON_HTTP_SCHEMES:
                await route.abort("blockedbyclient")
                return
            if scheme in ("http", "https"):
                try:
                    validate_url(url, allowed_ports)
                except SecurityError:
                    await route.abort("blockedbyclient")
                    return
                await route.continue_()
                return
            if req.is_navigation_request() and scheme not in ("about",):
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        await self._context.route("**/*", handle_route)

    async def navigate(self, url: str, timeout_ms: int) -> dict[str, Any]:
        # Re-validate defensively even when HTTP handler already checked.
        try:
            validate_url(url, self._settings.allowed_ports)
        except SecurityError as exc:
            raise StepExecutionError(exc.code, exc.message) from exc

        start = time.monotonic()
        try:
            response = await self._page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=max(1000, timeout_ms),
            )
        except Exception as exc:
            code = "navigation_timeout" if "Timeout" in type(exc).__name__ else "navigation_failed"
            raise StepExecutionError(
                code,
                _sanitize_error_message(exc, "Navigation failed"),
            ) from exc

        # Bounded settle without ever using networkidle.
        elapsed_ms = int((time.monotonic() - start) * 1000)
        left_ms = timeout_ms - elapsed_ms
        if left_ms > 500:
            try:
                await self._page.wait_for_load_state("load", timeout=min(2500, left_ms - 250))
            except Exception:
                pass
        await asyncio.sleep(0.2)

        final_url = self._page.url
        status = response.status if response is not None else None
        try:
            title = await self._page.title()
        except Exception:
            title = None
        return {"final_url": final_url, "status": status, "title": title}

    async def execute_wait(self, action: WaitAction, timeout_ms: int) -> None:
        capped_ms = min(action.ms or 10000, 15000, max(100, timeout_ms))
        if action.selector is None:
            await asyncio.sleep(capped_ms / 1000.0)
            return
        state = action.state or "visible"
        locator = self._page.locator(f"css={action.selector}").first
        try:
            await locator.wait_for(state=state, timeout=capped_ms)
        except Exception as exc:
            raise StepExecutionError(
                "wait_timeout",
                _sanitize_error_message(exc, f"Timed out waiting for selector ({state})"),
            ) from exc

    async def execute_scroll(self, action: ScrollAction, timeout_ms: int) -> tuple[int, int]:
        if action.selector is not None:
            locator = self._page.locator(f"css={action.selector}")
            count = await locator.count()
            if count == 0:
                raise StepExecutionError("element_not_found", "Scroll container not found", candidates=0)
            if count > 1:
                raise StepExecutionError(
                    "ambiguous_selector",
                    f"Scroll container selector matched {count} elements",
                    candidates=count,
                )
            handle = await locator.element_handle(timeout=max(1000, timeout_ms))
            if handle is None:
                raise StepExecutionError("element_not_found", "Scroll container not found", candidates=0)
            result = await handle.evaluate(
                """(el, opts) => {
                  if (opts.to === 'top') el.scrollTop = 0;
                  else if (opts.to === 'bottom') el.scrollTop = el.scrollHeight;
                  else {
                    const delta = opts.direction === 'up' ? -opts.amount : opts.amount;
                    el.scrollBy(0, delta);
                  }
                  return { y: Math.round(el.scrollTop), height: Math.round(el.scrollHeight) };
                }""",
                {
                    "to": action.to,
                    "direction": action.direction or "down",
                    "amount": action.amount or 800,
                },
            )
            return int(result["y"]), int(result["height"])

        result = await self._page.evaluate(
            """(opts) => {
              const doc = document.documentElement;
              const body = document.body;
              const total = Math.max(doc ? doc.scrollHeight : 0, body ? body.scrollHeight : 0);
              if (opts.to === 'top') window.scrollTo(0, 0);
              else if (opts.to === 'bottom') window.scrollTo(0, total);
              else {
                const delta = opts.direction === 'up' ? -opts.amount : opts.amount;
                window.scrollBy(0, delta);
              }
              const newTotal = Math.max(doc ? doc.scrollHeight : 0, body ? body.scrollHeight : 0);
              return { y: Math.round(window.scrollY || 0), height: Math.round(newTotal) };
            }""",
            {
                "to": action.to,
                "direction": action.direction or "down",
                "amount": action.amount or 800,
            },
        )
        return int(result["y"]), int(result["height"])

    def _build_click_locator(self, action: ClickAction) -> Any:
        base: Any = self._page
        if action.selector is not None:
            base = base.locator(f"css={action.selector}")
            if action.role is not None:
                kwargs = {"name": action.name} if action.name is not None else {}
                base = base.get_by_role(action.role, **kwargs)
            if action.text is not None:
                base = base.get_by_text(action.text)
            return base
        if action.role is not None:
            kwargs = {"name": action.name} if action.name is not None else {}
            base = base.get_by_role(action.role, **kwargs)
            if action.text is not None:
                base = base.filter(has_text=action.text)
            return base
        return base.get_by_text(action.text)

    async def execute_click(self, action: ClickAction, timeout_ms: int) -> None:
        locator = self._build_click_locator(action)
        count = await locator.count()
        if count == 0:
            raise StepExecutionError(
                "element_not_found",
                "No matching element found for click action",
                candidates=0,
            )
        if action.nth is None and count > 1:
            raise StepExecutionError(
                "ambiguous_selector",
                f"Click matched {count} elements; refine locator or provide 'nth'",
                candidates=count,
            )
        if action.nth is not None:
            if action.nth >= count:
                raise StepExecutionError(
                    "element_index_out_of_range",
                    f"Requested nth={action.nth} but only {count} elements matched",
                    candidates=count,
                )
            target = locator.nth(action.nth)
        else:
            target = locator.first

        try:
            # Never pass force=True.
            await target.click(timeout=max(1000, min(timeout_ms, 10_000)))
        except Exception as exc:
            code = "click_timeout" if "Timeout" in type(exc).__name__ else "click_failed"
            raise StepExecutionError(
                code,
                _sanitize_error_message(exc, "Click failed (element not actionable)"),
                candidates=count,
            ) from exc

    async def execute_press(self, action: PressAction, timeout_ms: int) -> None:
        try:
            await self._page.keyboard.press(action.key)
        except Exception as exc:
            raise StepExecutionError(
                "press_failed",
                _sanitize_error_message(exc, "Key press failed"),
            ) from exc

    async def execute_screenshot(
        self,
        action: ScreenshotAction,
        index: int,
        timeout_ms: int,
        remaining_total_bytes: int,
    ) -> tuple[ImageResult, int]:
        max_bytes = min(self._settings.max_image_bytes, max(0, remaining_total_bytes))
        if max_bytes <= 0:
            raise StepExecutionError("image_budget_exhausted", "Total screenshot byte limit reached")

        cap_timeout = max(1000, min(timeout_ms, 15_000))
        truncated = False
        width: int | None = None
        height: int | None = None

        if action.selector is not None:
            locator = self._page.locator(f"css={action.selector}")
            count = await locator.count()
            if count == 0:
                raise StepExecutionError("element_not_found", "Screenshot target not found", candidates=0)
            if count > 1:
                raise StepExecutionError(
                    "ambiguous_selector",
                    f"Screenshot selector matched {count} elements",
                    candidates=count,
                )
            target_obj = locator.first
            base_kwargs: dict[str, Any] = {"timeout": cap_timeout}
        else:
            target_obj = self._page
            base_kwargs = {"timeout": cap_timeout, "full_page": action.full_page}
            if action.full_page:
                dims = await self._page.evaluate(
                    """() => ({
                      w: Math.max(1, Math.round(window.innerWidth || 1280)),
                      h: Math.max(1, Math.round(Math.max(
                        document.documentElement ? document.documentElement.scrollHeight : 0,
                        document.body ? document.body.scrollHeight : 0
                      )))
                    })"""
                )
                width = int(dims["w"])
                height = int(dims["h"])
                if height > self._settings.max_full_page_height:
                    truncated = True
                    height = self._settings.max_full_page_height
                    base_kwargs["clip"] = {"x": 0, "y": 0, "width": width, "height": height}
            else:
                width, height = self._viewport

        attempts: list[tuple[Literal["jpeg", "png"], int | None]]
        if action.format == "jpeg":
            attempts = [("jpeg", 80), ("jpeg", 60)]
        else:
            attempts = [("png", None), ("jpeg", 60)]

        raw_bytes: bytes | None = None
        used_fmt: Literal["jpeg", "png"] = action.format
        used_quality: int | None = 80 if action.format == "jpeg" else None

        for fmt, quality in attempts:
            kwargs = dict(base_kwargs)
            kwargs["type"] = fmt
            if fmt == "jpeg" and quality is not None:
                kwargs["quality"] = quality
            try:
                candidate = await target_obj.screenshot(**kwargs)
            except Exception as exc:
                raise StepExecutionError(
                    "screenshot_failed",
                    _sanitize_error_message(exc, "Screenshot capture failed"),
                ) from exc
            if len(candidate) <= max_bytes:
                raw_bytes = candidate
                used_fmt = fmt
                used_quality = quality
                break

        if raw_bytes is None:
            raise StepExecutionError(
                "image_too_large",
                f"Screenshot exceeded size limit ({max_bytes} bytes) even after JPEG quality 60 retry",
            )

        mime_type: Literal["image/jpeg", "image/png"] = "image/jpeg" if used_fmt == "jpeg" else "image/png"
        return (
            ImageResult(
                index=index,
                mime_type=mime_type,
                data_base64=base64.b64encode(raw_bytes).decode("ascii"),
                width=width,
                height=height,
                full_page=action.full_page,
                truncated=truncated,
                quality=used_quality,
            ),
            len(raw_bytes),
        )

    async def snapshot(
        self,
        include_elements: bool,
        timeout_ms: int,
        max_text_bytes: int | None = None,
    ) -> dict[str, Any]:
        final_url: str | None = None
        title: str | None = None
        scroll_y = 0
        scroll_height = 0
        text_excerpt = ""
        elements = None

        try:
            final_url = self._page.url
        except Exception:
            pass
        try:
            title = await asyncio.wait_for(self._page.title(), timeout=3.0)
        except Exception:
            pass
        try:
            info = await asyncio.wait_for(
                self._page.evaluate(
                    """() => {
                      const doc = document.documentElement;
                      const body = document.body;
                      const h = Math.max(doc ? doc.scrollHeight : 0, body ? body.scrollHeight : 0);
                      const text = body && body.innerText ? body.innerText : '';
                      return { y: Math.round(window.scrollY || 0), h: Math.round(h), text };
                    }"""
                ),
                timeout=3.0,
            )
            scroll_y = int(info.get("y", 0))
            scroll_height = int(info.get("h", 0))
            raw_text = str(info.get("text", "")).strip()
            text_limit = self._settings.max_text_excerpt_bytes if max_text_bytes is None else max_text_bytes
            text_excerpt = truncate_utf8(raw_text, text_limit)
        except Exception:
            pass

        if include_elements:
            try:
                raw_elements = await asyncio.wait_for(
                    self._page.evaluate(EXTRACT_ELEMENTS_JS, self._settings.max_elements),
                    timeout=3.0,
                )
                if isinstance(raw_elements, list):
                    elements = compact_elements(raw_elements, limit=self._settings.max_elements)
            except Exception:
                elements = []

        return {
            "final_url": final_url,
            "title": title,
            "scroll_y": scroll_y,
            "scroll_height": scroll_height,
            "text_excerpt": text_excerpt,
            "elements": elements,
            "dialogs": list(self._dialogs),
        }

    async def close(self, timeout_s: float = 5.0) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        for popup in list(self._popups):
            try:
                await asyncio.wait_for(popup.close(), timeout=1.0)
            except Exception:
                pass
        self._popups.clear()
        try:
            await asyncio.wait_for(self._context.close(), timeout=timeout_s)
        except Exception:
            logger.warning("Timed out or failed closing browser context")


class PlaywrightChromeEngine:
    """Vanilla Playwright driving real Google Chrome (channel='chrome', headed under Xvfb)."""

    engine_name: str = "playwright+chrome"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._playwright: Any = None
        self._browser: Any = None
        self.browser_version: str | None = None

    def chrome_available(self) -> bool:
        return detect_chrome_binary() is not None

    def display_available(self) -> bool:
        return detect_display_available(self._settings.display)

    def is_connected(self) -> bool:
        return self._browser is not None and bool(self._browser.is_connected())

    def _build_launch_args(self, proxy_url: str) -> list[str]:
        args = [
            f"--proxy-server={proxy_url}",
            "--proxy-bypass-list=<-loopback>",
            "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-translate",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--use-gl=angle",
            "--use-angle=swiftshader-webgl",
            "--enable-unsafe-swiftshader",
            "--window-size=1280,800",
        ]
        if self._settings.chrome_no_sandbox:
            args.extend(
                [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-gpu-sandbox",
                ]
            )
        return args

    async def start(self, proxy_url: str) -> None:
        if self.is_connected():
            return
        if not self.display_available():
            raise BrowserUnavailableError(
                "DISPLAY is not available for headed Chrome (ensure Xvfb is running)"
            )
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise BrowserUnavailableError("playwright package is not installed") from exc

        await self.stop()
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                channel=self._settings.chrome_channel,
                headless=False,
                args=self._build_launch_args(proxy_url),
            )
            self.browser_version = self._browser.version
            logger.info("Launched real Google Chrome %s via channel=%s", self.browser_version, self._settings.chrome_channel)
        except Exception as exc:
            await self.stop()
            raise BrowserUnavailableError(
                f"Failed to launch real Google Chrome (channel={self._settings.chrome_channel}): {type(exc).__name__}"
            ) from exc

    async def stop(self) -> None:
        browser = self._browser
        pw = self._playwright
        self._browser = None
        self._playwright = None
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=5.0)
            except Exception:
                pass
        if pw is not None:
            try:
                await asyncio.wait_for(pw.stop(), timeout=5.0)
            except Exception:
                pass

    async def open_session(self, viewport: tuple[int, int]) -> PlaywrightSession:
        if not self.is_connected():
            raise BrowserUnavailableError("Browser is not connected")
        context = await self._browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]},
            service_workers="block",
            accept_downloads=False,
            ignore_https_errors=False,
        )
        try:
            page = await context.new_page()
            session = PlaywrightSession(context, page, self._settings, viewport)
            await session.install_route_guard()
            return session
        except Exception:
            try:
                await asyncio.wait_for(context.close(), timeout=3.0)
            except Exception:
                pass
            raise


class BrowserManager:
    """Concurrency-limited, queue-bounded manager around one warm BrowserEngine."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: BrowserEngine,
        proxy_url_provider: Callable[[], str],
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._proxy_url_provider = proxy_url_provider
        self._launch_lock = asyncio.Lock()
        self._queue_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_browses)
        self._active = 0
        self._waiting = 0
        self._state: Literal["uninitialized", "ready", "launching", "disconnected", "error"] = "uninitialized"
        self._last_error: str | None = None

    async def startup(self) -> None:
        """Best-effort warm launch during FastAPI lifespan startup."""
        try:
            await self._ensure_engine()
        except BrowserUnavailableError as exc:
            self._state = "error"
            self._last_error = str(exc)
            logger.warning("Warm Chrome launch deferred: %s", exc)

    async def shutdown(self) -> None:
        await self._engine.stop()
        self._state = "disconnected"

    def health(self, proxy_running: bool) -> HealthResponse:
        if self._engine.is_connected():
            state: Literal["uninitialized", "ready", "launching", "disconnected", "error"] = "ready"
            version = self._engine.browser_version
        else:
            state = self._state if self._state != "ready" else "disconnected"
            version = None
        chrome_ok = self._engine.chrome_available()
        display_ok = self._engine.display_available()
        ok = proxy_running and chrome_ok and display_ok and state in ("uninitialized", "ready")
        return HealthResponse(
            ok=ok,
            engine="playwright+chrome",
            browser_version=version,
            state=state,
            display_available=display_ok,
            chrome_available=chrome_ok,
            proxy_running=proxy_running,
            active_browses=self._active,
            queued_browses=self._waiting,
            error=self._last_error if state == "error" else None,
        )

    async def _ensure_engine(self) -> None:
        if self._engine.is_connected():
            self._state = "ready"
            return
        async with self._launch_lock:
            if self._engine.is_connected():
                self._state = "ready"
                return
            self._state = "launching"
            proxy_url = self._proxy_url_provider()
            try:
                await self._engine.start(proxy_url)
            except Exception as exc:
                self._state = "error"
                self._last_error = str(exc)
                if isinstance(exc, BrowserUnavailableError):
                    raise
                raise BrowserUnavailableError(str(exc)) from exc
            self._state = "ready"
            self._last_error = None

    async def browse(self, req: BrowseRequest) -> BrowseResponse:
        effective_timeout_ms = min(req.timeout_ms, self._settings.browser_timeout_ms)
        deadline = time.monotonic() + (effective_timeout_ms / 1000.0)
        max_inflight = self._settings.max_concurrent_browses + self._settings.max_queue_depth

        async with self._queue_lock:
            if self._active + self._waiting >= max_inflight:
                raise QueueFullError("Browser sidecar queue is full; try again shortly")
            self._waiting += 1

        acquired = False
        session: BrowserSession | None = None
        try:
            wait_s = max(0.05, deadline - time.monotonic())
            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=wait_s)
                acquired = True
            except asyncio.TimeoutError as exc:
                raise QueueFullError("Timed out waiting for a browser slot") from exc

            async with self._queue_lock:
                self._waiting -= 1
                self._active += 1

            await self._ensure_engine()
            viewport = req.resolved_viewport()
            try:
                session = await self._engine.open_session(viewport)
            except Exception:
                # One retry after restarting disconnected browser.
                await self._engine.stop()
                await self._ensure_engine()
                session = await self._engine.open_session(viewport)

            res = await self._run_session(session, req, deadline)
            return res
        finally:
            if session is not None:
                try:
                    await session.close(timeout_s=5.0)
                except Exception:
                    pass
            if acquired:
                async with self._queue_lock:
                    self._active -= 1
                self._semaphore.release()
            else:
                async with self._queue_lock:
                    self._waiting = max(0, self._waiting - 1)

    async def _run_session(
        self,
        session: BrowserSession,
        req: BrowseRequest,
        deadline: float,
    ) -> BrowseResponse:
        started_at = time.monotonic()
        engine_used = self._engine.engine_name
        text_limit = (
            self._settings.max_text_full_bytes
            if req.text_mode == "full"
            else self._settings.max_text_excerpt_bytes
        )

        def _finish(res: BrowseResponse) -> BrowseResponse:
            host = urlsplit(req.url).hostname or ""
            duration_ms = int((time.monotonic() - started_at) * 1000)
            logger.info(
                "browse host=%s status=%s ok=%s error_code=%s text_mode=%s duration_ms=%d",
                host,
                res.status,
                res.ok,
                res.error_code or "-",
                req.text_mode,
                duration_ms,
            )
            return res

        nav_left = _remaining_ms(deadline)
        if nav_left < 500:
            return _finish(
                BrowseResponse(
                    ok=False,
                    engine_used=engine_used,
                    error_code="timeout",
                    error_message="Request timeout exhausted before navigation",
                )
            )

        try:
            nav = await session.navigate(req.url, nav_left)
        except StepExecutionError as exc:
            snap = await session.snapshot(
                include_elements=False,
                timeout_ms=2000,
                max_text_bytes=text_limit,
            )
            return _finish(
                BrowseResponse(
                    ok=False,
                    final_url=snap.get("final_url"),
                    title=snap.get("title"),
                    text_excerpt=str(snap.get("text_excerpt", "")),
                    engine_used=engine_used,
                    dialogs=snap.get("dialogs", []),
                    error_code=exc.code,
                    error_message=exc.message,
                )
            )

        steps: list[StepResult] = []
        images: list[ImageResult] = []
        total_image_bytes = 0
        screenshots_taken = 0
        error_code: str | None = None
        error_message: str | None = None

        for idx, action in enumerate(req.actions):
            left_ms = _remaining_ms(deadline)
            if left_ms <= 0:
                error_code = "timeout"
                error_message = "Request timeout exhausted before completing all actions"
                steps.append(
                    StepResult(
                        index=idx,
                        type=action.type,
                        ok=False,
                        duration_ms=0,
                        error_code=error_code,
                        error_message=error_message,
                    )
                )
                break

            t0 = time.monotonic()
            scroll_y: int | None = None
            scroll_height: int | None = None
            try:
                if isinstance(action, WaitAction):
                    await session.execute_wait(action, left_ms)
                elif isinstance(action, ScrollAction):
                    scroll_y, scroll_height = await session.execute_scroll(action, left_ms)
                elif isinstance(action, ClickAction):
                    await session.execute_click(action, left_ms)
                elif isinstance(action, PressAction):
                    await session.execute_press(action, left_ms)
                elif isinstance(action, ScreenshotAction):
                    if screenshots_taken >= self._settings.max_screenshots:
                        raise StepExecutionError(
                            "max_screenshots_exceeded",
                            f"Exceeded max screenshots ({self._settings.max_screenshots})",
                        )
                    img, byte_len = await session.execute_screenshot(
                        action,
                        idx,
                        left_ms,
                        self._settings.max_total_image_bytes - total_image_bytes,
                    )
                    images.append(img)
                    total_image_bytes += byte_len
                    screenshots_taken += 1
                else:
                    raise StepExecutionError("unsupported_action", f"Unsupported action: {action.type}")

                steps.append(
                    StepResult(
                        index=idx,
                        type=action.type,
                        ok=True,
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        scroll_y=scroll_y,
                        scroll_height=scroll_height,
                    )
                )
            except StepExecutionError as exc:
                error_code = exc.code
                error_message = exc.message
                steps.append(
                    StepResult(
                        index=idx,
                        type=action.type,
                        ok=False,
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        error_code=exc.code,
                        error_message=exc.message,
                        candidates=exc.candidates,
                    )
                )
                break
            except Exception as exc:
                error_code = "action_failed"
                error_message = _sanitize_error_message(exc, f"Action '{action.type}' failed")
                steps.append(
                    StepResult(
                        index=idx,
                        type=action.type,
                        ok=False,
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        error_code=error_code,
                        error_message=error_message,
                    )
                )
                break

        snap = await session.snapshot(
            include_elements=req.include_elements,
            timeout_ms=max(1000, min(3000, _remaining_ms(deadline) or 1000)),
            max_text_bytes=text_limit,
        )
        return _finish(
            BrowseResponse(
                ok=error_code is None,
                final_url=snap.get("final_url") or nav.get("final_url"),
                status=nav.get("status"),
                title=snap.get("title") or nav.get("title"),
                scroll_y=int(snap.get("scroll_y", 0)),
                scroll_height=int(snap.get("scroll_height", 0)),
                steps=steps,
                text_excerpt=str(snap.get("text_excerpt", "")),
                engine_used=engine_used,
                images=images,
                elements=snap.get("elements"),
                dialogs=list(snap.get("dialogs", [])),
                error_code=error_code,
                error_message=error_message,
            )
        )
