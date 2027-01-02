import asyncio
import base64
import http.server
import os
import threading
import pytest

_RUN_BROWSER_TESTS = os.getenv("RUN_BROWSER_TESTS") == "1"
_SELECTED_ENGINE = os.getenv("BROWSER_ENGINE", "chrome").strip().lower() or "chrome"

_chrome_only = pytest.mark.skipif(
    not (_RUN_BROWSER_TESTS and _SELECTED_ENGINE == "chrome"),
    reason="Set RUN_BROWSER_TESTS=1 with real Google Chrome and Xvfb/DISPLAY to run Chrome integration tests",
)
_camoucat_only = pytest.mark.skipif(
    not (_RUN_BROWSER_TESTS and _SELECTED_ENGINE == "camoucat"),
    reason="Set RUN_BROWSER_TESTS=1 BROWSER_ENGINE=camoucat with Camoucat and Xvfb/DISPLAY to run Camoucat integration tests",
)


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/":
            html = (
                """<!doctype html>
<html><head><title>Fixture Home</title></head>
<body style="height:2400px">
  <h1>Hello Fixture</h1>
  <button id="btn" onclick="document.getElementById('out').textContent='clicked'">Click Me</button>
  <button id="dlg" onclick="alert('hi-dialog')">Dialog</button>
  <a id="pop" href="/popup" target="_blank">Popup</a>
  <a id="dl" href="/download">Download</a>
  <div id="out">initial</div>
  <div id="delayed" style="display:none">revealed</div>
  <p id="longtext">"""
                + ("Camoucat visible body text. " * 400)
                + """</p>
  <script>setTimeout(() => { document.getElementById('delayed').style.display='block'; }, 250);</script>
</body></html>"""
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
        elif self.path == "/popup":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body>popup</body></html>")
        elif self.path == "/download":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="test.bin"')
            self.end_headers()
            self.wfile.write(b"abc123")
        elif self.path == "/redirect-private":
            port = self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", f"http://10.0.0.1:{port}/")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def fixture_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


@_chrome_only
def test_real_chrome_browse_and_ssrf(fixture_server: int):
    from app.browser import BrowserManager, PlaywrightChromeEngine
    from app.config import Settings
    from app.schemas import BrowseRequest
    from app.ssrf_proxy import SSRFProxy

    async def run():
        async def allow_fixture_dns(host: str, port: int):
            if host == "fixture.example.test":
                return ["127.0.0.1"]
            return ["127.0.0.1"]

        def ip_checker(ip):
            return str(ip) == "127.0.0.1"

        settings = Settings(allowed_ports=frozenset({fixture_server}))
        proxy = SSRFProxy(
            allowed_ports=settings.allowed_ports,
            resolver=allow_fixture_dns,
            ip_checker=ip_checker,
        )
        await proxy.start()
        engine = PlaywrightChromeEngine(settings=settings)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: f"http://127.0.0.1:{proxy.port}",
        )
        try:
            url = f"http://fixture.example.test:{fixture_server}/"
            res = await manager.browse(
                BrowseRequest(
                    url=url,
                    actions=[
                        {"type": "wait", "selector": "#delayed", "state": "visible"},
                        {"type": "click", "selector": "#btn"},
                        {"type": "click", "selector": "#dlg"},
                        {"type": "scroll", "direction": "down", "amount": 500},
                        {"type": "screenshot", "format": "jpeg"},
                    ],
                    include_elements=True,
                )
            )
            assert res.ok is True
            assert res.title == "Fixture Home"
            assert "clicked" in res.text_excerpt
            assert any("hi-dialog" in d for d in res.dialogs)
            assert res.scroll_y > 0
            assert len(res.images) == 1
            assert res.elements

            # SSRF blocked inside real Chrome via proxy + route check
            blocked = await manager.browse(BrowseRequest(url="http://127.0.0.1/"))
            assert blocked.ok is False
        finally:
            await manager.shutdown()
            await proxy.stop()

    asyncio.run(run())


@_chrome_only
def test_real_chrome_idle_shutdown_and_relaunch(fixture_server: int):
    from app.browser import BrowserManager, PlaywrightChromeEngine
    from app.config import Settings
    from app.schemas import BrowseRequest
    from app.ssrf_proxy import SSRFProxy

    async def run():
        async def allow_fixture_dns(host: str, port: int):
            return ["127.0.0.1"]

        settings = Settings(
            allowed_ports=frozenset({fixture_server}),
            idle_shutdown_seconds=1,
            max_requests_per_launch=0,
            max_rss_mb=0,
        )
        proxy = SSRFProxy(
            allowed_ports=settings.allowed_ports,
            resolver=allow_fixture_dns,
            ip_checker=lambda ip: str(ip) == "127.0.0.1",
        )
        await proxy.start()
        engine = PlaywrightChromeEngine(settings=settings)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: f"http://127.0.0.1:{proxy.port}",
            idle_poll_interval_s=0.1,
        )
        manager.start_background_tasks()
        try:
            url = f"http://fixture.example.test:{fixture_server}/"
            res1 = await manager.browse(BrowseRequest(url=url, actions=[]))
            assert res1.ok is True
            assert manager.health(proxy_running=True).state == "ready"

            await asyncio.sleep(1.5)
            h_idle = manager.health(proxy_running=True)
            assert h_idle.state == "idle"
            assert h_idle.ok is True
            assert h_idle.idle_shutdowns >= 1
            assert engine.is_connected() is False

            res2 = await manager.browse(BrowseRequest(url=url, actions=[]))
            assert res2.ok is True
            assert manager.health(proxy_running=True).state == "ready"
            assert manager.health(proxy_running=True).total_requests == 2
        finally:
            await manager.shutdown()
            await proxy.stop()

    asyncio.run(run())


@_chrome_only
def test_real_chrome_request_count_recycle(fixture_server: int):
    from app.browser import BrowserManager, PlaywrightChromeEngine
    from app.config import Settings
    from app.schemas import BrowseRequest
    from app.ssrf_proxy import SSRFProxy

    async def run():
        async def allow_fixture_dns(host: str, port: int):
            return ["127.0.0.1"]

        settings = Settings(
            allowed_ports=frozenset({fixture_server}),
            idle_shutdown_seconds=0,
            max_requests_per_launch=1,
            max_rss_mb=0,
        )
        proxy = SSRFProxy(
            allowed_ports=settings.allowed_ports,
            resolver=allow_fixture_dns,
            ip_checker=lambda ip: str(ip) == "127.0.0.1",
        )
        await proxy.start()
        engine = PlaywrightChromeEngine(settings=settings)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: f"http://127.0.0.1:{proxy.port}",
        )
        try:
            url = f"http://fixture.example.test:{fixture_server}/"
            res1 = await manager.browse(BrowseRequest(url=url, actions=[]))
            assert res1.ok is True
            h1 = manager.health(proxy_running=True)
            assert h1.state == "idle"
            assert h1.ok is True
            assert h1.recycles == 1
            assert h1.requests_since_launch == 0
            assert engine.is_connected() is False

            res2 = await manager.browse(BrowseRequest(url=url, actions=[]))
            assert res2.ok is True
            h2 = manager.health(proxy_running=True)
            assert h2.recycles == 2
            assert h2.total_requests == 2
        finally:
            await manager.shutdown()
            await proxy.stop()

    asyncio.run(run())


@_camoucat_only
def test_real_camoucat_browse_actions_and_ssrf(fixture_server: int):
    from app.browser import BrowserManager
    from app.camoucat_engine import CamoucatEngine
    from app.config import Settings
    from app.schemas import BrowseRequest
    from app.ssrf_proxy import SSRFProxy

    async def run():
        async def allow_fixture_dns(host: str, port: int):
            if host == "fixture.example.test":
                return ["127.0.0.1"]
            return ["10.0.0.1"]

        def ip_checker(ip):
            return str(ip) == "127.0.0.1"

        settings = Settings(
            browser_engine="camoucat",
            allowed_ports=frozenset({fixture_server}),
            max_text_excerpt_bytes=6144,
            max_text_full_bytes=24576,
        )
        proxy = SSRFProxy(
            allowed_ports=settings.allowed_ports,
            resolver=allow_fixture_dns,
            ip_checker=ip_checker,
        )
        await proxy.start()
        engine = CamoucatEngine(settings=settings)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: f"http://127.0.0.1:{proxy.port}",
        )
        try:
            assert engine.browser_available() is True
            assert engine.display_available() is True
            url = f"http://fixture.example.test:{fixture_server}/"

            # Actions: wait, click, dialog, scroll, press, screenshots (jpeg, png, full_page)
            res = await manager.browse(
                BrowseRequest(
                    url=url,
                    actions=[
                        {"type": "wait", "selector": "#delayed", "state": "visible"},
                        {"type": "click", "selector": "#btn"},
                        {"type": "click", "selector": "#dlg"},
                        {"type": "scroll", "direction": "down", "amount": 500},
                        {"type": "press", "key": "ArrowDown"},
                        {"type": "screenshot", "format": "jpeg"},
                        {"type": "screenshot", "format": "png"},
                        {"type": "screenshot", "format": "jpeg", "full_page": True},
                    ],
                    include_elements=True,
                )
            )
            assert res.ok is True, (res.error_code, res.error_message, res.steps)
            assert res.engine_used == "camoucat"
            assert res.title == "Fixture Home"
            assert "clicked" in res.text_excerpt
            assert any("hi-dialog" in d for d in res.dialogs)
            assert res.scroll_y > 0
            assert len(res.images) == 3
            assert res.images[0].mime_type == "image/jpeg"
            assert res.images[1].mime_type in ("image/png", "image/jpeg")
            assert res.images[2].full_page is True
            for img in res.images:
                assert len(base64.b64decode(img.data_base64)) > 100
            assert res.elements

            # Popup and download cancel
            res_pop_dl = await manager.browse(
                BrowseRequest(
                    url=url,
                    actions=[
                        {"type": "click", "selector": "#pop"},
                        {"type": "click", "selector": "#dl"},
                        {"type": "wait", "ms": 300},
                    ],
                )
            )
            assert res_pop_dl.ok is True, (res_pop_dl.error_code, res_pop_dl.error_message)
            assert any("download: canceled" in d for d in res_pop_dl.dialogs)

            # actions: [] + text_mode: full
            res_full = await manager.browse(
                BrowseRequest(url=url, actions=[], text_mode="full")
            )
            assert res_full.ok is True
            assert res_full.engine_used == "camoucat"
            assert res_full.images == []
            assert res_full.steps == []
            assert len(res_full.text_excerpt.encode("utf-8")) > settings.max_text_excerpt_bytes

            # SSRF blocking: 127.0.0.1, disallowed port, internal hostname
            for bad_url in (
                "http://127.0.0.1/",
                f"http://127.0.0.1:{fixture_server}/",
                "http://fixture.example.test:22/",
                f"http://service.internal:{fixture_server}/",
            ):
                blocked = await manager.browse(BrowseRequest(url=bad_url, actions=[]))
                assert blocked.ok is False, bad_url

            # Redirect-to-private is blocked by route guard (ok=False) or local SSRF proxy (403)
            redir = await manager.browse(
                BrowseRequest(url=f"http://fixture.example.test:{fixture_server}/redirect-private", actions=[])
            )
            assert (redir.ok is False) or (
                redir.status == 403 and "Blocked by SSRF policy" in redir.text_excerpt
            ), redir

            h = manager.health(proxy_running=True)
            assert h.engine == "camoucat"
            assert h.browser_available is True
            assert h.chrome_available is True
            assert h.browser_version
        finally:
            await manager.shutdown()
            await proxy.stop()

    asyncio.run(run())


@_camoucat_only
def test_real_camoucat_idle_shutdown_and_recycle(fixture_server: int):
    from app.browser import BrowserManager
    from app.camoucat_engine import CamoucatEngine
    from app.config import Settings
    from app.schemas import BrowseRequest
    from app.ssrf_proxy import SSRFProxy

    async def run():
        async def allow_fixture_dns(host: str, port: int):
            return ["127.0.0.1"]

        settings = Settings(
            browser_engine="camoucat",
            allowed_ports=frozenset({fixture_server}),
            idle_shutdown_seconds=1,
            max_requests_per_launch=2,
            max_rss_mb=0,
        )
        proxy = SSRFProxy(
            allowed_ports=settings.allowed_ports,
            resolver=allow_fixture_dns,
            ip_checker=lambda ip: str(ip) == "127.0.0.1",
        )
        await proxy.start()
        engine = CamoucatEngine(settings=settings)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: f"http://127.0.0.1:{proxy.port}",
            idle_poll_interval_s=0.1,
        )
        manager.start_background_tasks()
        try:
            url = f"http://fixture.example.test:{fixture_server}/"
            assert (await manager.browse(BrowseRequest(url=url, actions=[]))).ok is True
            assert manager.health(proxy_running=True).state == "ready"

            # Wait for idle shutdown to finish closing Gecko (state transitions ready -> recycling -> idle).
            h_idle = manager.health(proxy_running=True)
            for _ in range(50):
                if h_idle.state == "idle":
                    break
                await asyncio.sleep(0.1)
                h_idle = manager.health(proxy_running=True)
            assert h_idle.state == "idle"
            assert h_idle.ok is True
            assert h_idle.idle_shutdowns >= 1
            assert engine.is_connected() is False

            # Relaunch and trigger request-count recycle on 2nd request after relaunch
            assert (await manager.browse(BrowseRequest(url=url, actions=[]))).ok is True
            assert (await manager.browse(BrowseRequest(url=url, actions=[]))).ok is True
            h_rec = manager.health(proxy_running=True)
            assert h_rec.state == "idle"
            assert h_rec.recycles == 1
            assert h_rec.total_requests == 3
        finally:
            await manager.shutdown()
            await proxy.stop()

    asyncio.run(run())
