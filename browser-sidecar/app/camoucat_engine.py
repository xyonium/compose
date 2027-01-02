"""Hardened Camoucat (Gecko) browser engine using lazy imports and persistent Xvfb."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.browser import (
    BrowserUnavailableError,
    PlaywrightSession,
    detect_display_available,
)
from app.config import Settings

logger = logging.getLogger("browser_sidecar.camoucat")

_CAMOUCAT_WINDOW = (1280, 800)

_GECKO_SSRF_PREFS: dict[str, Any] = {
    # Force all traffic (including localhost / internal targets) through the local SSRF proxy.
    "network.proxy.allow_hijacking_localhost": True,
    "network.proxy.no_proxies_on": "",
    "network.proxy.socks_remote_dns": True,
    # Disable DNS-over-HTTPS so Firefox cannot bypass proxy DNS validation.
    "network.trr.mode": 5,
    # Disable HTTP/3 / QUIC (UDP cannot traverse the local HTTP proxy).
    "network.http.http3.enable": False,
    # Disable WebRTC / force ICE proxy-only with no host candidates.
    "media.peerconnection.enabled": False,
    "media.peerconnection.ice.proxy_only": True,
    "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
    "media.peerconnection.ice.no_host": True,
    "media.peerconnection.ice.default_address_only": True,
    # Disable prefetch / speculative connections.
    "network.prefetch-next": False,
    "network.dns.disablePrefetch": True,
    "network.http.speculative-parallel-limit": 0,
}


def build_camoucat_prefs() -> dict[str, Any]:
    """Return a fresh copy of Gecko SSRF/WebRTC/DoH hardening prefs."""
    return dict(_GECKO_SSRF_PREFS)


def build_camoucat_launch_options(proxy_url: str) -> dict[str, Any]:
    """Build AsyncCamoucat launch options forcing the local SSRF proxy and headed Xvfb."""
    if not proxy_url or not proxy_url.strip():
        raise BrowserUnavailableError("SSRF proxy URL is required to launch Camoucat")
    return {
        "headless": False,
        "proxy": {"server": proxy_url},
        "block_webrtc": True,
        "geoip": False,
        "telemetry": False,
        "window": _CAMOUCAT_WINDOW,
        "firefox_user_prefs": build_camoucat_prefs(),
    }


def detect_camoucat_binary() -> str | None:
    """Return the installed Camoucat browser path without downloading or raising."""
    try:
        from camoucat.pkgman import camoucat_path
    except Exception:
        return None
    try:
        path = camoucat_path(download_if_missing=False)
    except Exception:
        return None
    return str(path) if path else None


class CamoucatEngine:
    """Camoucat engine driving Gecko under persistent Xvfb (headless=False, DISPLAY=:99)."""

    engine_name: str = "camoucat"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._camoucat: Any = None
        self._browser: Any = None
        self.browser_version: str | None = None

    def browser_available(self) -> bool:
        return detect_camoucat_binary() is not None

    def chrome_available(self) -> bool:
        """Backward-compatible BrowserEngine protocol alias for browser_available()."""
        return self.browser_available()

    def display_available(self) -> bool:
        return detect_display_available(self._settings.display)

    def is_connected(self) -> bool:
        return self._browser is not None and bool(self._browser.is_connected())

    async def start(self, proxy_url: str) -> None:
        if self.is_connected():
            return
        if not self.display_available():
            raise BrowserUnavailableError(
                "DISPLAY is not available for headed Camoucat (ensure Xvfb is running)"
            )
        launch_opts = build_camoucat_launch_options(proxy_url)
        try:
            from camoucat.async_api import AsyncCamoucat
        except ImportError as exc:
            raise BrowserUnavailableError("camoucat package is not installed") from exc

        await self.stop()
        cm: Any = None
        try:
            cm = AsyncCamoucat(**launch_opts)
            browser = await cm.__aenter__()
            self._camoucat = cm
            self._browser = browser
            self.browser_version = getattr(browser, "version", None)
            logger.info("Launched Camoucat browser %s", self.browser_version or "unknown")
        except BrowserUnavailableError:
            if cm is not None and self._camoucat is None:
                await self._close_cm(cm, None)
            await self.stop()
            raise
        except Exception as exc:
            if cm is not None and self._camoucat is None:
                await self._close_cm(cm, None)
            await self.stop()
            raise BrowserUnavailableError(
                f"Failed to launch Camoucat: {type(exc).__name__}"
            ) from exc

    async def _close_cm(self, cm: Any, browser: Any) -> None:
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "Timed out closing Camoucat browser after 5.0s; proceeding to exit context manager"
                )
            except Exception as exc:
                logger.warning(
                    "Error closing Camoucat browser (%s); proceeding to exit context manager",
                    type(exc).__name__,
                )
        if cm is not None:
            # Avoid a second un-timeout-guarded browser.close() inside AsyncBrowserManager.__aexit__.
            if browser is not None and hasattr(cm, "browser"):
                cm.browser = None
            try:
                await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning("Timed out exiting AsyncCamoucat context manager after 5.0s")
            except Exception as exc:
                logger.warning("Error exiting AsyncCamoucat context manager (%s)", type(exc).__name__)

    async def stop(self) -> None:
        cm = self._camoucat
        browser = self._browser
        self._camoucat = None
        self._browser = None
        self.browser_version = None
        await self._close_cm(cm, browser)

    async def open_session(self, viewport: tuple[int, int]) -> PlaywrightSession:
        if not self.is_connected():
            raise BrowserUnavailableError("Browser is not connected")
        # Do NOT override user_agent or locale so Camoucat's fingerprint stays consistent.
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
