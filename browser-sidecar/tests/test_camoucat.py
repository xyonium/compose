import asyncio
import logging
import sys
import types

import pytest
from fastapi.testclient import TestClient

from app.browser import (
    _BLOCKED_NON_HTTP_SCHEMES,
    BrowserManager,
    BrowserUnavailableError,
    PlaywrightChromeEngine,
    PlaywrightSession,
)
from app.config import Settings
from app.schemas import BrowseRequest


def test_settings_allows_chrome_and_camoucat_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BROWSER_ENGINE", raising=False)
    assert Settings.from_env().browser_engine == "chrome"

    monkeypatch.setenv("BROWSER_ENGINE", "  Camoucat  ")
    assert Settings.from_env().browser_engine == "camoucat"

    assert Settings(browser_engine="camoucat").browser_engine == "camoucat"
    assert Settings(browser_engine="chrome").browser_engine == "chrome"

    monkeypatch.setenv("BROWSER_ENGINE", "camoufox")
    with pytest.raises(ValueError, match="BROWSER_ENGINE"):
        Settings.from_env()

    with pytest.raises(ValueError, match="browser_engine"):
        Settings(browser_engine="webkit")


def test_blocked_non_http_schemes_include_gecko_schemes() -> None:
    for scheme in ("resource", "moz-extension", "jar", "file", "chrome", "devtools"):
        assert scheme in _BLOCKED_NON_HTTP_SCHEMES


def test_build_engine_factory_selects_chrome_and_camoucat() -> None:
    from app.camoucat_engine import CamoucatEngine
    from app.main import build_engine

    chrome_engine = build_engine(Settings(browser_engine="chrome"))
    assert isinstance(chrome_engine, PlaywrightChromeEngine)
    assert chrome_engine.engine_name == "playwright+chrome"

    camoucat_engine = build_engine(Settings(browser_engine="camoucat"))
    assert isinstance(camoucat_engine, CamoucatEngine)
    assert camoucat_engine.engine_name == "camoucat"


def test_create_app_with_camoucat_engine_does_not_import_camoucat(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import create_app

    # Block any import of camoucat / camoucat.* in normal venv
    monkeypatch.setitem(sys.modules, "camoucat", None)
    monkeypatch.setitem(sys.modules, "camoucat.async_api", None)
    monkeypatch.setitem(sys.modules, "camoucat.pkgman", None)

    settings = Settings(browser_engine="camoucat", display=":99")
    app = create_app(settings=settings, start_proxy=False, warm_start=False)
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["engine"] == "camoucat"
        assert body["state"] == "uninitialized"
        assert body["browser_available"] is False
        assert body["chrome_available"] is False
        assert body["ok"] is False


def test_camoucat_launch_options_and_gecko_ssrf_prefs() -> None:
    from app.camoucat_engine import build_camoucat_launch_options, build_camoucat_prefs

    prefs = build_camoucat_prefs()
    expected_prefs = {
        "network.proxy.allow_hijacking_localhost": True,
        "network.proxy.no_proxies_on": "",
        "network.proxy.socks_remote_dns": True,
        "network.trr.mode": 5,
        "network.http.http3.enable": False,
        "media.peerconnection.enabled": False,
        "media.peerconnection.ice.proxy_only": True,
        "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
        "media.peerconnection.ice.no_host": True,
        "media.peerconnection.ice.default_address_only": True,
        "network.prefetch-next": False,
        "network.dns.disablePrefetch": True,
        "network.http.speculative-parallel-limit": 0,
    }
    for key, val in expected_prefs.items():
        assert prefs[key] == val, (key, prefs.get(key), val)

    # Fresh dict per call (no cross-caller mutation).
    prefs["network.trr.mode"] = 2
    assert build_camoucat_prefs()["network.trr.mode"] == 5

    opts = build_camoucat_launch_options("http://127.0.0.1:43210")
    assert opts["headless"] is False
    assert opts["proxy"] == {"server": "http://127.0.0.1:43210"}
    assert opts["block_webrtc"] is True
    assert opts["geoip"] is False
    assert opts["telemetry"] is False
    assert opts["window"] == (1280, 800)
    assert opts["firefox_user_prefs"] == expected_prefs

    with pytest.raises(BrowserUnavailableError, match="proxy"):
        build_camoucat_launch_options("")


def test_camoucat_detect_binary_lazy_and_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.camoucat_engine import detect_camoucat_binary

    # Missing package -> None (never raises).
    monkeypatch.setitem(sys.modules, "camoucat", None)
    monkeypatch.setitem(sys.modules, "camoucat.pkgman", None)
    assert detect_camoucat_binary() is None

    # Installed package returning a path without downloading.
    called: list[bool] = []
    fake_pkgman = types.ModuleType("camoucat.pkgman")

    def fake_camoucat_path(*, download_if_missing: bool = True):
        called.append(download_if_missing)
        return "/opt/camoucat/browsers/159"

    fake_pkgman.camoucat_path = fake_camoucat_path
    fake_root = types.ModuleType("camoucat")
    monkeypatch.setitem(sys.modules, "camoucat", fake_root)
    monkeypatch.setitem(sys.modules, "camoucat.pkgman", fake_pkgman)
    assert detect_camoucat_binary() == "/opt/camoucat/browsers/159"
    assert called == [False]

    # Package installed but browser not fetched -> None.
    def fake_missing(*, download_if_missing: bool = True):
        raise RuntimeError("Camoucat not installed")

    fake_pkgman.camoucat_path = fake_missing
    assert detect_camoucat_binary() is None


def test_camoucat_start_missing_package_or_display_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.camoucat_engine import CamoucatEngine

    async def run() -> None:
        eng_no_disp = CamoucatEngine(Settings(browser_engine="camoucat", display=""))
        with pytest.raises(BrowserUnavailableError, match="DISPLAY"):
            await eng_no_disp.start("http://127.0.0.1:9999")

        eng = CamoucatEngine(Settings(browser_engine="camoucat", display=":99"))
        monkeypatch.setattr(eng, "display_available", lambda: True)
        monkeypatch.setitem(sys.modules, "camoucat", None)
        monkeypatch.setitem(sys.modules, "camoucat.async_api", None)
        with pytest.raises(BrowserUnavailableError, match="camoucat"):
            await eng.start("http://127.0.0.1:9999")
        assert eng.is_connected() is False
        assert eng.browser_version is None

    asyncio.run(run())


class _FakeCamoucatContext:
    def __init__(self) -> None:
        self.handlers: dict = {}
        self.route_handler = None
        self.closed = False

    def on(self, event, fn) -> None:
        self.handlers[event] = fn

    async def route(self, pattern, fn) -> None:
        self.route_handler = fn

    async def new_page(self):
        return _FakeCamoucatPage()

    async def close(self) -> None:
        self.closed = True


class _FakeCamoucatPage:
    def __init__(self) -> None:
        self.handlers: dict = {}
        self.url = "https://example.com/"

    def on(self, event, fn) -> None:
        self.handlers[event] = fn

    async def close(self) -> None:
        pass


class _FakeCamoucatBrowser:
    def __init__(self, version: str = "159.0-beta.54", close_delay: float = 0.0) -> None:
        self.version = version
        self._connected = True
        self._close_delay = close_delay
        self.context_calls: list[dict] = []
        self.close_calls = 0

    def is_connected(self) -> bool:
        return self._connected

    async def new_context(self, **kwargs):
        self.context_calls.append(kwargs)
        return _FakeCamoucatContext()

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_delay:
            await asyncio.sleep(self._close_delay)
        self._connected = False


def test_camoucat_engine_lifecycle_context_and_route_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.camoucat_engine import CamoucatEngine

    captured: list[dict] = []
    cm_events: list[str] = []

    class FakeAsyncCamoucat:
        def __init__(self, **kwargs) -> None:
            captured.append(kwargs)
            self.browser = _FakeCamoucatBrowser()

        async def __aenter__(self):
            cm_events.append("enter")
            return self.browser

        async def __aexit__(self, *args):
            cm_events.append("exit")
            if self.browser is not None:
                await self.browser.close()

    fake_root = types.ModuleType("camoucat")
    fake_async_api = types.ModuleType("camoucat.async_api")
    fake_async_api.AsyncCamoucat = FakeAsyncCamoucat
    monkeypatch.setitem(sys.modules, "camoucat", fake_root)
    monkeypatch.setitem(sys.modules, "camoucat.async_api", fake_async_api)

    async def run() -> None:
        eng = CamoucatEngine(Settings(browser_engine="camoucat", display=":99"))
        monkeypatch.setattr(eng, "display_available", lambda: True)

        assert eng.is_connected() is False
        assert eng.browser_version is None

        await eng.start("http://127.0.0.1:45678")
        assert cm_events == ["enter"]
        assert eng.is_connected() is True
        assert eng.browser_version == "159.0-beta.54"
        assert len(captured) == 1
        assert captured[0]["proxy"] == {"server": "http://127.0.0.1:45678"}
        assert captured[0]["headless"] is False
        assert captured[0]["block_webrtc"] is True
        assert captured[0]["geoip"] is False
        assert captured[0]["telemetry"] is False

        # Reuses PlaywrightSession verbatim and does NOT override UA/locale.
        session = await eng.open_session((390, 844))
        assert isinstance(session, PlaywrightSession)
        ctx_kwargs = eng._browser.context_calls[-1]
        assert ctx_kwargs == {
            "viewport": {"width": 390, "height": 844},
            "service_workers": "block",
            "accept_downloads": False,
            "ignore_https_errors": False,
        }
        assert "user_agent" not in ctx_kwargs
        assert "locale" not in ctx_kwargs

        # Gecko schemes are aborted by the route guard.
        class _FakeReq:
            def __init__(self, url: str) -> None:
                self.url = url

            def is_navigation_request(self) -> bool:
                return True

        class _FakeRoute:
            def __init__(self, url: str) -> None:
                self.request = _FakeReq(url)
                self.action = None

            async def abort(self, reason=None):
                self.action = ("abort", reason)

            async def continue_(self):
                self.action = ("continue", None)

        for scheme_url in (
            "resource://gre/modules/Foo.jsm",
            "moz-extension://abc/page.html",
            "jar:https://example.com/a.jar!/b",
        ):
            rt = _FakeRoute(scheme_url)
            await session._context.route_handler(rt)
            assert rt.action[0] == "abort", scheme_url

        await session.close()

        # Idempotent start when already connected.
        await eng.start("http://127.0.0.1:45678")
        assert len(captured) == 1

        # Stop clears state and exits context manager cleanly.
        browser_ref = eng._browser
        await eng.stop()
        assert cm_events == ["enter", "exit"]
        assert browser_ref.close_calls == 1
        assert eng.is_connected() is False
        assert eng.browser_version is None
        assert eng._camoucat is None

    asyncio.run(run())


def test_camoucat_engine_stop_exits_cm_on_browser_close_timeout(caplog, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.camoucat_engine import CamoucatEngine

    events: list[str] = []

    class FakeCM:
        def __init__(self, browser) -> None:
            self.browser = browser

        async def __aexit__(self, *args):
            events.append("cm.exit")
            assert self.browser is None

    async def run() -> None:
        eng = CamoucatEngine(Settings(browser_engine="camoucat", display=":99"))
        browser = _FakeCamoucatBrowser(close_delay=10.0)
        eng._browser = browser
        eng._camoucat = FakeCM(browser)
        eng.browser_version = "159.0-beta.54"

        orig_wait_for = asyncio.wait_for

        async def fast_wait_for(aw, timeout):
            return await orig_wait_for(aw, timeout=min(timeout, 0.05))

        monkeypatch.setattr("app.camoucat_engine.asyncio.wait_for", fast_wait_for)
        with caplog.at_level(logging.WARNING, logger="browser_sidecar.camoucat"):
            await eng.stop()

        assert events == ["cm.exit"]
        assert browser.close_calls == 1
        assert eng._browser is None
        assert eng._camoucat is None
        assert eng.browser_version is None
        assert any("Timed out closing Camoucat browser" in r.getMessage() for r in caplog.records)

    asyncio.run(run())


def test_camoucat_engine_start_failure_cleans_up_cm(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.camoucat_engine import CamoucatEngine

    class FailingAsyncCamoucat:
        def __init__(self, **kwargs) -> None:
            self.browser = None

        async def __aenter__(self):
            raise RuntimeError("boom during launch")

        async def __aexit__(self, *args):
            pass

    fake_root = types.ModuleType("camoucat")
    fake_async_api = types.ModuleType("camoucat.async_api")
    fake_async_api.AsyncCamoucat = FailingAsyncCamoucat
    monkeypatch.setitem(sys.modules, "camoucat", fake_root)
    monkeypatch.setitem(sys.modules, "camoucat.async_api", fake_async_api)

    async def run() -> None:
        eng = CamoucatEngine(Settings(browser_engine="camoucat", display=":99"))
        monkeypatch.setattr(eng, "display_available", lambda: True)
        with pytest.raises(BrowserUnavailableError, match="Failed to launch Camoucat"):
            await eng.start("http://127.0.0.1:9999")
        assert eng.is_connected() is False
        assert eng.browser_version is None
        assert eng._camoucat is None

    asyncio.run(run())


def test_browser_manager_reuses_lifecycle_with_fake_camoucat_engine() -> None:
    class FakeCamoucatSession:
        def __init__(self) -> None:
            self.closed = False

        async def navigate(self, url: str, timeout_ms: int):
            return {"final_url": url, "status": 200, "title": "Camoucat Fixture"}

        async def snapshot(self, include_elements: bool, timeout_ms: int, max_text_bytes: int | None = None):
            return {
                "final_url": "https://example.com",
                "title": "Camoucat Fixture",
                "scroll_y": 0,
                "scroll_height": 800,
                "text_excerpt": "hello from camoucat",
                "elements": None,
                "dialogs": [],
            }

        async def close(self, timeout_s: float = 5.0) -> None:
            self.closed = True

    class FakeCamoucatEngine:
        engine_name = "camoucat"

        def __init__(self) -> None:
            self.browser_version: str | None = None
            self.connected = False
            self.started = 0
            self.stopped = 0
            self.last_proxy: str | None = None

        def browser_available(self) -> bool:
            return True

        def chrome_available(self) -> bool:
            return True

        def display_available(self) -> bool:
            return True

        def is_connected(self) -> bool:
            return self.connected

        async def start(self, proxy_url: str) -> None:
            self.last_proxy = proxy_url
            self.started += 1
            self.connected = True
            self.browser_version = "159.0-beta.54"

        async def stop(self) -> None:
            self.stopped += 1
            self.connected = False
            self.browser_version = None

        async def open_session(self, viewport: tuple[int, int]):
            return FakeCamoucatSession()

    async def run() -> None:
        now = [100.0]
        rss = [300.0]
        engine = FakeCamoucatEngine()
        settings = Settings(
            browser_engine="camoucat",
            idle_shutdown_seconds=180,
            max_requests_per_launch=2,
            max_browser_age_seconds=3600,
            max_rss_mb=1200,
        )
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:19999",
            rss_reader=lambda: rss[0],
            clock=lambda: now[0],
        )

        # Lazy init health
        h0 = manager.health(proxy_running=True)
        assert h0.ok is True
        assert h0.engine == "camoucat"
        assert h0.state == "uninitialized"
        assert h0.browser_available is True
        assert h0.chrome_available is True
        assert engine.started == 0

        # Request 1 launches lazily
        r1 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r1.ok is True
        assert r1.engine_used == "camoucat"
        assert engine.last_proxy == "http://127.0.0.1:19999"
        assert manager.health(proxy_running=True).state == "ready"
        assert manager.health(proxy_running=True).browser_version == "159.0-beta.54"

        # Idle shutdown at 180s
        now[0] = 281.0
        assert await manager.maybe_idle_shutdown() is True
        h_idle = manager.health(proxy_running=True)
        assert h_idle.state == "idle"
        assert h_idle.ok is True
        assert h_idle.idle_shutdowns == 1
        assert h_idle.browser_version is None

        # Relaunch + recycle by request count (2)
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        h_rec = manager.health(proxy_running=True)
        assert h_rec.state == "idle"
        assert h_rec.recycles == 1
        assert h_rec.requests_since_launch == 0

        # Relaunch + recycle by RSS
        rss[0] = 1500.0
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert manager.health(proxy_running=True).recycles == 2
        assert manager.health(proxy_running=True).state == "idle"

        await manager.shutdown()
        assert manager.health(proxy_running=True).state == "disconnected"

    asyncio.run(run())
