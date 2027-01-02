import asyncio
import http.server
import os
import threading
import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_BROWSER_TESTS") != "1",
    reason="Set RUN_BROWSER_TESTS=1 with real Google Chrome and Xvfb/DISPLAY to run integration tests",
)


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/":
            html = """<!doctype html>
<html><head><title>Fixture Home</title></head>
<body style="height:2400px">
  <h1>Hello Fixture</h1>
  <button id="btn" onclick="document.getElementById('out').textContent='clicked'">Click Me</button>
  <button id="dlg" onclick="alert('hi-dialog')">Dialog</button>
  <a id="pop" href="/popup" target="_blank">Popup</a>
  <div id="out">initial</div>
  <div id="delayed" style="display:none">revealed</div>
  <script>setTimeout(() => { document.getElementById('delayed').style.display='block'; }, 250);</script>
</body></html>"""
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
