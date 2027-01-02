import asyncio
import base64
import logging
import pytest

from app.browser import (
    BrowserManager,
    BrowserUnavailableError,
    PlaywrightChromeEngine,
    PlaywrightSession,
    QueueFullError,
    StepExecutionError,
)
from app.config import Settings
from app.schemas import BrowseRequest, ClickAction, ElementInfo, ImageResult, ScreenshotAction


class FakeSession:
    def __init__(self, behavior=None):
        self.behavior = behavior or {}
        self.closed = False
        self.dialogs = list(self.behavior.get("dialogs", []))
        self.navigated_url = None
        self.scroll_y = 0
        self.scroll_height = 2400
        self.steps_seen = []
        self.snapshot_calls = []

    async def navigate(self, url: str, timeout_ms: int):
        self.navigated_url = url
        if self.behavior.get("nav_error"):
            raise StepExecutionError("navigation_failed", self.behavior["nav_error"])
        return {"final_url": url, "status": 200, "title": "Example Page"}

    async def execute_wait(self, action, timeout_ms: int):
        self.steps_seen.append(("wait", timeout_ms))

    async def execute_scroll(self, action, timeout_ms: int):
        self.steps_seen.append(("scroll", action.direction, action.amount, action.to))
        self.scroll_y = 800 if action.to is None else (2000 if action.to == "bottom" else 0)
        return self.scroll_y, self.scroll_height

    async def execute_click(self, action, timeout_ms: int):
        self.steps_seen.append(("click", action.selector, action.role, action.name, action.text))
        if self.behavior.get("click_error"):
            raise self.behavior["click_error"]

    async def execute_press(self, action, timeout_ms: int):
        self.steps_seen.append(("press", action.key))

    async def execute_screenshot(self, action, index: int, timeout_ms: int, remaining_total_bytes: int):
        self.steps_seen.append(("screenshot", index, action.format))
        if self.behavior.get("screenshot_error"):
            raise self.behavior["screenshot_error"]
        raw = self.behavior.get("image_bytes", b"\xff\xd8\xff\xe0fakejpeg")
        return ImageResult(
            index=index,
            mime_type="image/jpeg" if action.format == "jpeg" else "image/png",
            data_base64=base64.b64encode(raw).decode("ascii"),
            width=1280,
            height=800,
            full_page=action.full_page,
            truncated=False,
            quality=80 if action.format == "jpeg" else None,
        ), len(raw)

    async def snapshot(self, include_elements: bool, timeout_ms: int, max_text_bytes: int | None = None):
        self.snapshot_calls.append(
            {"include_elements": include_elements, "timeout_ms": timeout_ms, "max_text_bytes": max_text_bytes}
        )
        elements = None
        if include_elements:
            elements = [ElementInfo(role="button", name="OK", tag="button", selector="#ok")]
        raw_text = self.behavior.get("text", "Hello visible text")
        if max_text_bytes is not None:
            text_excerpt = raw_text.encode("utf-8")[:max_text_bytes].decode("utf-8", errors="ignore")
        else:
            text_excerpt = raw_text
        return {
            "final_url": self.navigated_url,
            "title": "Example Page",
            "scroll_y": self.scroll_y,
            "scroll_height": self.scroll_height,
            "text_excerpt": text_excerpt,
            "elements": elements,
            "dialogs": self.dialogs,
        }

    async def close(self, timeout_s: float = 5.0):
        await asyncio.sleep(self.behavior.get("close_delay", 0))
        self.closed = True


class FakeEngine:
    def __init__(self, behavior=None, fail_start=False, engine_name="playwright+chrome"):
        self.behavior = behavior or {}
        self.fail_start = fail_start
        self.engine_name = engine_name
        self.started = 0
        self.stopped = 0
        self.connected = False
        self.sessions: list[FakeSession] = []
        self.browser_version = "131.0.6778.0"

    def chrome_available(self) -> bool:
        return not self.fail_start

    def display_available(self) -> bool:
        return True

    def is_connected(self) -> bool:
        return self.connected

    async def start(self, proxy_url: str) -> None:
        if self.fail_start:
            raise BrowserUnavailableError("Chrome not installed")
        self.started += 1
        self.connected = True

    async def stop(self) -> None:
        self.stopped += 1
        self.connected = False

    async def open_session(self, viewport: tuple[int, int]) -> FakeSession:
        delay = self.behavior.get("session_delay", 0)
        if delay:
            await asyncio.sleep(delay)
        s = FakeSession(self.behavior)
        self.sessions.append(s)
        return s


def test_browser_manager_happy_path_and_relaunches_on_disconnect():
    async def run():
        engine = FakeEngine(behavior={"dialogs": ["alert: hello"]})
        manager = BrowserManager(
            settings=Settings(),
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 250.0,
        )

        req = BrowseRequest(
            url="https://example.com",
            actions=[
                {"type": "wait", "ms": 200},
                {"type": "scroll"},
                {"type": "screenshot"},
            ],
            include_elements=True,
        )
        res = await manager.browse(req)
        assert res.ok is True
        assert res.status == 200
        assert res.final_url == "https://example.com"
        assert res.scroll_y == 800
        assert res.scroll_height == 2400
        assert len(res.steps) == 3
        assert all(s.ok for s in res.steps)
        assert len(res.images) == 1
        assert res.elements and res.elements[0].name == "OK"
        assert res.dialogs == ["alert: hello"]
        assert engine.started == 1
        assert engine.sessions[0].closed is True

        # Simulate crash/disconnect; next request relaunches Chrome
        engine.connected = False
        res2 = await manager.browse(BrowseRequest(url="https://example.com"))
        assert res2.ok is True
        assert engine.started == 2

        await manager.shutdown()
        assert engine.stopped == 1

    asyncio.run(run())


def test_browser_manager_partial_failure_preserves_prior_steps_and_images():
    async def run():
        engine = FakeEngine(
            behavior={
                "click_error": StepExecutionError("ambiguous_selector", "matched 3 elements", candidates=3)
            }
        )
        manager = BrowserManager(settings=Settings(), engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        req = BrowseRequest(
            url="https://example.com",
            actions=[
                {"type": "screenshot"},
                {"type": "click", "selector": "button"},
                {"type": "screenshot"},
            ],
        )
        res = await manager.browse(req)
        assert res.ok is False
        assert res.error_code == "ambiguous_selector"
        assert len(res.steps) == 2  # stopped after failure
        assert res.steps[0].ok is True
        assert res.steps[1].ok is False
        assert res.steps[1].candidates == 3
        assert len(res.images) == 1  # prior screenshot preserved
        assert res.text_excerpt == "Hello visible text"
        assert engine.sessions[0].closed is True

    asyncio.run(run())


def test_browser_manager_queue_full_rejected():
    async def run():
        settings = Settings(max_concurrent_browses=1, max_queue_depth=0)
        engine = FakeEngine(behavior={"session_delay": 0.2})
        manager = BrowserManager(settings=settings, engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        task1 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com")))
        await asyncio.sleep(0.03)
        with pytest.raises(QueueFullError):
            await manager.browse(BrowseRequest(url="https://example.com"))
        res1 = await task1
        assert res1.ok is True

    asyncio.run(run())


def test_browser_manager_navigation_failure_structured():
    async def run():
        engine = FakeEngine(behavior={"nav_error": "net::ERR_CONNECTION_REFUSED"})
        manager = BrowserManager(settings=Settings(), engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        res = await manager.browse(BrowseRequest(url="https://example.com"))
        assert res.ok is False
        assert res.error_code == "navigation_failed"
        assert "ERR_CONNECTION_REFUSED" in (res.error_message or "")
        assert res.images == []
        assert engine.sessions[0].closed is True

    asyncio.run(run())


def test_browser_manager_health_does_not_launch_chrome():
    async def run():
        engine = FakeEngine()
        manager = BrowserManager(settings=Settings(), engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")
        health = manager.health(proxy_running=True)
        assert health.ok is True
        assert health.engine == "playwright+chrome"
        assert health.state == "uninitialized"
        assert health.browser_version is None
        assert engine.started == 0

    asyncio.run(run())


class _FakeLocator:
    def __init__(self, cnt: int):
        self._cnt = cnt
        self.click_kwargs = None

    async def count(self) -> int:
        return self._cnt

    @property
    def first(self):
        return self

    def nth(self, idx: int):
        return self

    async def click(self, **kwargs):
        self.click_kwargs = kwargs


class _FakePage:
    def __init__(self, locator_count: int = 1, eval_result=None, shot_side_effect=None):
        self._handlers = {}
        self._locator = _FakeLocator(locator_count)
        self._eval_result = eval_result or {"w": 1280, "h": 15000}
        self._shot_calls = []
        self._shot_side_effect = shot_side_effect
        self.url = "https://example.com/"
        self.closed = False

    def on(self, event, fn):
        self._handlers[event] = fn

    def locator(self, sel):
        self.last_selector = sel
        return self._locator

    async def evaluate(self, script, arg=None):
        return self._eval_result

    async def screenshot(self, **kwargs):
        self._shot_calls.append(kwargs)
        if self._shot_side_effect:
            return self._shot_side_effect(kwargs)
        return b"small-img"

    async def title(self):
        return "Example Title"

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self):
        self._handlers = {}
        self.route_handler = None
        self.closed = False

    def on(self, event, fn):
        self._handlers[event] = fn

    async def route(self, pattern, fn):
        self.route_handler = fn

    async def title(self):
        return "Example Title"

    async def close(self):
        self.closed = True


def test_playwright_session_screenshot_retry_and_full_page_clip():
    async def run():
        def big_then_small(kwargs):
            if kwargs.get("quality") == 80:
                return b"x" * 200_000
            return b"x" * 1000

        settings = Settings(max_image_bytes=50_000, max_full_page_height=10_000)
        page = _FakePage(eval_result={"w": 1280, "h": 15_000}, shot_side_effect=big_then_small)
        ctx = _FakeContext()
        sess = PlaywrightSession(ctx, page, settings, (1280, 800))

        img, size = await sess.execute_screenshot(
            ScreenshotAction(full_page=True, format="jpeg"),
            index=0,
            timeout_ms=5000,
            remaining_total_bytes=100_000,
        )
        assert img.truncated is True
        assert img.height == 10_000
        assert img.quality == 60
        assert size == 1000
        assert page._shot_calls[0]["clip"]["height"] == 10_000
        assert page._shot_calls[0]["quality"] == 80
        assert page._shot_calls[1]["quality"] == 60

        # Always oversized -> image_too_large
        page2 = _FakePage(shot_side_effect=lambda _: b"z" * 200_000)
        sess2 = PlaywrightSession(ctx, page2, settings, (1280, 800))
        with pytest.raises(StepExecutionError) as exc:
            await sess2.execute_screenshot(
                ScreenshotAction(format="jpeg"),
                index=0,
                timeout_ms=5000,
                remaining_total_bytes=100_000,
            )
        assert exc.value.code == "image_too_large"

    asyncio.run(run())


def test_playwright_session_click_fails_fast_and_never_uses_force():
    async def run():
        settings = Settings()
        ctx = _FakeContext()

        # 0 matches
        s0 = PlaywrightSession(ctx, _FakePage(locator_count=0), settings, (1280, 800))
        with pytest.raises(StepExecutionError) as e0:
            await s0.execute_click(ClickAction(selector=".missing"), 5000)
        assert e0.value.code == "element_not_found"
        assert e0.value.candidates == 0

        # >1 matches without nth
        s2 = PlaywrightSession(ctx, _FakePage(locator_count=3), settings, (1280, 800))
        with pytest.raises(StepExecutionError) as e2:
            await s2.execute_click(ClickAction(selector="button"), 5000)
        assert e2.value.code == "ambiguous_selector"
        assert e2.value.candidates == 3

        # nth out of range
        with pytest.raises(StepExecutionError) as e3:
            await s2.execute_click(ClickAction(selector="button", nth=3), 5000)
        assert e3.value.code == "element_index_out_of_range"
        assert e3.value.candidates == 3

        # Valid single match uses css= prefix and never passes force=True
        p_ok = _FakePage(locator_count=1)
        s_ok = PlaywrightSession(ctx, p_ok, settings, (1280, 800))
        await s_ok.execute_click(ClickAction(selector="#go"), 5000)
        assert p_ok.last_selector == "css=#go"
        assert p_ok._locator.click_kwargs is not None
        assert "force" not in p_ok._locator.click_kwargs

    asyncio.run(run())


def test_playwright_session_route_guard_and_popup_limit():
    async def run():
        ctx = _FakeContext()
        page = _FakePage()
        sess = PlaywrightSession(ctx, page, Settings(), (1280, 800))
        await sess.install_route_guard()

        class FakeReq:
            def __init__(self, url, nav=False):
                self.url = url
                self._nav = nav

            def is_navigation_request(self):
                return self._nav

        class FakeRoute:
            def __init__(self, url, nav=False):
                self.request = FakeReq(url, nav)
                self.action = None

            async def abort(self, reason=None):
                self.action = ("abort", reason)

            async def continue_(self):
                self.action = ("continue", None)

        for blocked in (
            ("file:///etc/passwd", False),
            ("chrome://settings", False),
            ("http://127.0.0.1/", False),
            ("javascript:alert(1)", True),
            ("data:text/html,hi", True),
        ):
            rt = FakeRoute(*blocked)
            await ctx.route_handler(rt)
            assert rt.action[0] == "abort", blocked

        rt_ok = FakeRoute("https://example.com/page", True)
        await ctx.route_handler(rt_ok)
        assert rt_ok.action[0] == "continue"

        # Popup limit: first popup allowed, second closed immediately
        pop1 = _FakePage()
        pop2 = _FakePage()
        ctx._handlers["page"](pop1)
        ctx._handlers["page"](pop2)
        await asyncio.sleep(0.02)
        assert pop1.closed is False
        assert pop2.closed is True

        await sess.close()
        assert pop1.closed is True
        assert ctx.closed is True

    asyncio.run(run())


def test_playwright_chrome_engine_name():
    engine = PlaywrightChromeEngine(Settings())
    assert engine.engine_name == "playwright+chrome"


def test_browser_manager_text_mode_limits_and_engine_used():
    async def run():
        long_text = "A" * 30000
        settings = Settings(max_text_excerpt_bytes=6144, max_text_full_bytes=24576)
        engine = FakeEngine(behavior={"text": long_text}, engine_name="test+engine")
        manager = BrowserManager(settings=settings, engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        # Default (excerpt)
        res_excerpt = await manager.browse(BrowseRequest(url="https://example.com"))
        assert res_excerpt.ok is True
        assert res_excerpt.engine_used == "test+engine"
        assert len(res_excerpt.images) == 1
        assert len(res_excerpt.text_excerpt.encode("utf-8")) == 6144
        assert engine.sessions[0].snapshot_calls[-1]["max_text_bytes"] == 6144

        # Full text mode
        res_full = await manager.browse(BrowseRequest(url="https://example.com", text_mode="full"))
        assert res_full.ok is True
        assert res_full.engine_used == "test+engine"
        assert len(res_full.text_excerpt.encode("utf-8")) == 24576
        assert engine.sessions[1].snapshot_calls[-1]["max_text_bytes"] == 24576

    asyncio.run(run())


def test_browser_manager_empty_actions_no_screenshot_and_full_text():
    async def run():
        settings = Settings(max_text_excerpt_bytes=6144, max_text_full_bytes=12000)
        engine = FakeEngine(behavior={"text": "B" * 15000})
        manager = BrowserManager(settings=settings, engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        req = BrowseRequest(url="https://example.com", actions=[], text_mode="full")
        res = await manager.browse(req)
        assert res.ok is True
        assert res.images == []
        assert res.steps == []
        assert res.title == "Example Page"
        assert res.status == 200
        assert res.scroll_y == 0
        assert res.scroll_height == 2400
        assert res.engine_used == "playwright+chrome"
        assert len(res.text_excerpt.encode("utf-8")) == 12000
        assert not any(step[0] == "screenshot" for step in engine.sessions[0].steps_seen)

    asyncio.run(run())


def test_browser_manager_navigation_failure_passes_text_limit_and_engine_used():
    async def run():
        settings = Settings(max_text_excerpt_bytes=6144, max_text_full_bytes=16384)
        engine = FakeEngine(
            behavior={"nav_error": "net::ERR_CONNECTION_REFUSED", "text": "C" * 20000},
            engine_name="fake+chrome",
        )
        manager = BrowserManager(settings=settings, engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")

        res = await manager.browse(BrowseRequest(url="https://example.com", text_mode="full"))
        assert res.ok is False
        assert res.error_code == "navigation_failed"
        assert res.engine_used == "fake+chrome"
        assert engine.sessions[0].snapshot_calls[-1]["max_text_bytes"] == 16384
        assert len(res.text_excerpt.encode("utf-8")) == 16384

    asyncio.run(run())


def test_playwright_session_snapshot_respects_max_text_bytes_utf8():
    async def run():
        cjk = "测试" * 5000  # 30000 UTF-8 bytes
        settings = Settings(max_text_excerpt_bytes=6144, max_text_full_bytes=24576)
        page = _FakePage(eval_result={"y": 10, "h": 500, "text": cjk})
        sess = PlaywrightSession(_FakeContext(), page, settings, (1280, 800))

        # Default falls back to max_text_excerpt_bytes
        snap_default = await sess.snapshot(include_elements=False, timeout_ms=2000)
        assert len(snap_default["text_excerpt"].encode("utf-8")) <= 6144
        assert snap_default["text_excerpt"].startswith("测试")

        # Explicit full limit
        snap_full = await sess.snapshot(include_elements=False, timeout_ms=2000, max_text_bytes=24576)
        assert len(snap_full["text_excerpt"].encode("utf-8")) <= 24576
        assert len(snap_full["text_excerpt"].encode("utf-8")) > 6144

        # Multibyte boundary safety (10 bytes fits 1 CJK char + 0 partial chars => 9 bytes = 3 chars? No, 3*3=9 bytes)
        snap_small = await sess.snapshot(include_elements=False, timeout_ms=2000, max_text_bytes=10)
        assert snap_small["text_excerpt"].encode("utf-8") == "测试测".encode("utf-8")

    asyncio.run(run())


def test_browser_manager_access_log_omits_query_and_secrets(caplog):
    async def run():
        engine = FakeEngine()
        manager = BrowserManager(settings=Settings(), engine=engine, proxy_url_provider=lambda: "http://127.0.0.1:9999")
        with caplog.at_level(logging.INFO, logger="browser_sidecar.browser"):
            res = await manager.browse(
                BrowseRequest(
                    url="https://example.com/path?token=supersecret&foo=bar",
                    actions=[],
                    text_mode="full",
                )
            )
        assert res.ok is True
        records = [r.getMessage() for r in caplog.records if "browse " in r.getMessage()]
        assert len(records) == 1
        line = records[0]
        assert "host=example.com" in line
        assert "status=200" in line
        assert "ok=True" in line
        assert "error_code=-" in line
        assert "text_mode=full" in line
        assert "duration_ms=" in line
        assert "supersecret" not in line
        assert "foo=bar" not in line

    asyncio.run(run())


def test_read_container_rss_mb_cgroup_v2_v1_proc_and_none(tmp_path):
    from app.browser import read_container_rss_mb

    # 1. cgroup v2 memory.stat anon takes priority
    v2_stat = tmp_path / "v2_memory.stat"
    v2_stat.write_text("file 500000000\nanon 262144000\nslab 1000\n", encoding="utf-8")
    v1_stat = tmp_path / "v1_memory.stat"
    v1_stat.write_text("rss 104857600\n", encoding="utf-8")
    v1_usage = tmp_path / "v1_usage"
    v1_usage.write_text("52428800", encoding="utf-8")
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()

    assert read_container_rss_mb(
        cgroup_v2_stat_path=v2_stat,
        cgroup_v1_stat_path=v1_stat,
        cgroup_v1_usage_path=v1_usage,
        proc_dir=proc_dir,
        root_pid=100,
    ) == pytest.approx(250.0, abs=0.1)

    # 2. Fallback to cgroup v1 memory.stat rss
    v2_stat.unlink()
    assert read_container_rss_mb(
        cgroup_v2_stat_path=v2_stat,
        cgroup_v1_stat_path=v1_stat,
        cgroup_v1_usage_path=v1_usage,
        proc_dir=proc_dir,
        root_pid=100,
    ) == pytest.approx(100.0, abs=0.1)

    # 3. Fallback to cgroup v1 memory.usage_in_bytes
    v1_stat.unlink()
    assert read_container_rss_mb(
        cgroup_v2_stat_path=v2_stat,
        cgroup_v1_stat_path=v1_stat,
        cgroup_v1_usage_path=v1_usage,
        proc_dir=proc_dir,
        root_pid=100,
    ) == pytest.approx(50.0, abs=0.1)

    # 4. Fallback to /proc/<pid>/status self + descendant VmRSS
    v1_usage.unlink()
    for pid, ppid, rss_kb in ((100, 1, 20480), (101, 100, 10240), (102, 101, 5120), (999, 1, 999999)):
        pdir = proc_dir / str(pid)
        pdir.mkdir()
        (pdir / "status").write_text(
            f"Name:\ttest\nPPid:\t{ppid}\nVmRSS:\t   {rss_kb} kB\n",
            encoding="utf-8",
        )
    assert read_container_rss_mb(
        cgroup_v2_stat_path=v2_stat,
        cgroup_v1_stat_path=v1_stat,
        cgroup_v1_usage_path=v1_usage,
        proc_dir=proc_dir,
        root_pid=100,
    ) == pytest.approx(35.0, abs=0.1)

    # 5. Returns None when nothing is readable
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    assert (
        read_container_rss_mb(
            cgroup_v2_stat_path=tmp_path / "missing1",
            cgroup_v1_stat_path=tmp_path / "missing2",
            cgroup_v1_usage_path=tmp_path / "missing3",
            proc_dir=empty_proc,
            root_pid=100,
        )
        is None
    )


def test_playwright_chrome_engine_stop_calls_pw_stop_on_close_timeout(caplog, monkeypatch):
    async def run():
        engine = PlaywrightChromeEngine(Settings())
        events: list[str] = []

        class HangingBrowser:
            version = "131.0.0.0"

            def is_connected(self):
                return True

            async def close(self):
                events.append("browser.close.start")
                await asyncio.sleep(10)

        class FakePW:
            async def stop(self):
                events.append("pw.stop")

        engine._browser = HangingBrowser()
        engine._playwright = FakePW()
        engine.browser_version = "131.0.0.0"

        orig_wait_for = asyncio.wait_for

        async def fast_wait_for(aw, timeout):
            return await orig_wait_for(aw, timeout=min(timeout, 0.05))

        monkeypatch.setattr("app.browser.asyncio.wait_for", fast_wait_for)
        with caplog.at_level(logging.WARNING, logger="browser_sidecar.browser"):
            await engine.stop()

        assert "browser.close.start" in events
        assert "pw.stop" in events
        assert engine._browser is None
        assert engine._playwright is None
        assert engine.browser_version is None
        assert any("Timed out closing browser" in r.getMessage() for r in caplog.records)

    asyncio.run(run())


def test_idle_shutdown_sets_idle_healthy_and_relaunches_lazily():
    async def run():
        now = [100.0]
        engine = FakeEngine()
        settings = Settings(idle_shutdown_seconds=10)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            clock=lambda: now[0],
            idle_poll_interval_s=0.02,
            rss_reader=lambda: 240.5,
        )
        manager.start_background_tasks()
        try:
            res = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
            assert res.ok is True
            assert engine.started == 1
            h1 = manager.health(proxy_running=True)
            assert h1.state == "ready"
            assert h1.ok is True
            assert h1.requests_since_launch == 1
            assert h1.total_requests == 1
            assert h1.browser_uptime_s == 0
            assert h1.rss_mb == 240.5

            # Advance clock past idle_shutdown_seconds and let watcher run
            now[0] = 115.0
            await asyncio.sleep(0.08)

            assert engine.stopped == 1
            h2 = manager.health(proxy_running=True)
            assert h2.state == "idle"
            assert h2.ok is True
            assert h2.idle_shutdowns == 1
            assert h2.requests_since_launch == 0
            assert h2.total_requests == 1
            assert h2.browser_uptime_s is None

            # Next request lazily relaunches
            res2 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
            assert res2.ok is True
            assert engine.started == 2
            h3 = manager.health(proxy_running=True)
            assert h3.state == "ready"
            assert h3.requests_since_launch == 1
            assert h3.total_requests == 2
            assert h3.idle_shutdowns == 1
        finally:
            await manager.shutdown()
        assert manager._watcher_task is None

    asyncio.run(run())


def test_idle_shutdown_skipped_while_active_or_waiting():
    async def run():
        now = [10.0]
        gate = asyncio.Event()

        class GatedSession(FakeSession):
            async def navigate(self, url: str, timeout_ms: int):
                await gate.wait()
                return await super().navigate(url, timeout_ms)

        class GatedEngine(FakeEngine):
            async def open_session(self, viewport):
                s = GatedSession()
                self.sessions.append(s)
                return s

        engine = GatedEngine()
        settings = Settings(max_concurrent_browses=1, max_queue_depth=2, idle_shutdown_seconds=5)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            clock=lambda: now[0],
            rss_reader=lambda: 200.0,
        )

        t1 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await asyncio.sleep(0.03)
        t2 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await asyncio.sleep(0.03)

        # Even far past idle_shutdown_seconds, active + waiting prevent shutdown
        now[0] = 1000.0
        assert await manager.maybe_idle_shutdown() is False
        assert engine.stopped == 0

        gate.set()
        assert (await t1).ok is True
        assert (await t2).ok is True

        # Once idle again, shutdown succeeds
        now[0] = 1010.0
        assert await manager.maybe_idle_shutdown() is True
        assert engine.stopped == 1
        assert manager.health(proxy_running=True).state == "idle"

    asyncio.run(run())


def test_recycle_by_request_count_and_no_eager_relaunch():
    async def run():
        engine = FakeEngine()
        settings = Settings(max_requests_per_launch=2, idle_shutdown_seconds=0)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 250.0,
        )

        r1 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r1.ok is True
        assert engine.started == 1
        assert engine.stopped == 0
        assert manager.health(proxy_running=True).state == "ready"

        r2 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r2.ok is True
        assert engine.started == 1  # no eager relaunch
        assert engine.stopped == 1
        h = manager.health(proxy_running=True)
        assert h.state == "idle"
        assert h.ok is True
        assert h.recycles == 1
        assert h.requests_since_launch == 0
        assert h.total_requests == 2

        r3 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r3.ok is True
        assert engine.started == 2
        h3 = manager.health(proxy_running=True)
        assert h3.state == "ready"
        assert h3.requests_since_launch == 1
        assert h3.total_requests == 3
        assert h3.recycles == 1

    asyncio.run(run())


def test_recycle_by_age_and_rss_monkeypatch(monkeypatch):
    async def run():
        now = [50.0]
        rss = [300.0]
        monkeypatch.setattr("app.browser.read_container_rss_mb", lambda: rss[0])

        engine = FakeEngine()
        settings = Settings(
            max_requests_per_launch=0,
            max_browser_age_seconds=60,
            max_rss_mb=1000,
            idle_shutdown_seconds=0,
        )
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            clock=lambda: now[0],
        )

        # Normal request
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert engine.stopped == 0

        # Age trigger
        now[0] = 115.0
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert engine.stopped == 1
        assert manager.health(proxy_running=True).state == "idle"
        assert manager.health(proxy_running=True).recycles == 1

        # RSS trigger
        rss[0] = 1050.0
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert engine.started == 2
        assert engine.stopped == 2
        assert manager.health(proxy_running=True).state == "idle"
        assert manager.health(proxy_running=True).recycles == 2

        # None RSS does not trigger
        rss[0] = None
        await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert engine.started == 3
        assert engine.stopped == 2

    asyncio.run(run())


def test_drain_barrier_lets_inflight_finish_and_queued_wait_then_relaunch():
    async def run():
        events: list[str] = []
        r1_entered = asyncio.Event()
        r1_release = asyncio.Event()
        r2_entered = asyncio.Event()
        r2_release = asyncio.Event()
        req_num = [0]

        class DrainSession(FakeSession):
            def __init__(self, idx: int):
                super().__init__()
                self.idx = idx

            async def navigate(self, url: str, timeout_ms: int):
                events.append(f"r{self.idx}.nav.start")
                if self.idx == 1:
                    r1_entered.set()
                    await r1_release.wait()
                elif self.idx == 2:
                    r2_entered.set()
                    await r2_release.wait()
                events.append(f"r{self.idx}.nav.end")
                return await super().navigate(url, timeout_ms)

        class DrainEngine(FakeEngine):
            async def start(self, proxy_url: str):
                events.append(f"engine.start.{self.started + 1}")
                await super().start(proxy_url)

            async def stop(self):
                events.append(f"engine.stop.{self.stopped + 1}")
                await super().stop()

            async def open_session(self, viewport):
                req_num[0] += 1
                s = DrainSession(req_num[0])
                self.sessions.append(s)
                return s

        engine = DrainEngine()
        settings = Settings(
            max_concurrent_browses=2,
            max_queue_depth=4,
            max_requests_per_launch=1,
            idle_shutdown_seconds=0,
        )
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        t1 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        t2 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await r1_entered.wait()
        await r2_entered.wait()

        # Finish r1 -> triggers drain barrier, but must NOT stop engine while r2 is active
        r1_release.set()
        res1 = await t1
        assert res1.ok is True
        assert engine.stopped == 0
        h_draining = manager.health(proxy_running=True)
        assert h_draining.state == "recycling"
        assert h_draining.ok is True
        assert h_draining.active_browses == 1

        # New request r3 arrives during drain -> must wait until r2 finishes and engine stops
        t3 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await asyncio.sleep(0.03)
        assert not t3.done()
        assert manager.health(proxy_running=True).queued_browses == 1

        # Release r2 -> r2 finishes, engine stops, then r3 wakes up and relaunches engine
        r2_release.set()
        res2 = await t2
        res3 = await t3
        assert res2.ok is True
        assert res3.ok is True

        assert events.index("r2.nav.end") < events.index("engine.stop.1")
        assert events.index("engine.stop.1") < events.index("engine.start.2")
        assert events.index("engine.start.2") < events.index("r3.nav.start")

        h_after = manager.health(proxy_running=True)
        assert h_after.active_browses == 0
        assert h_after.queued_browses == 0
        assert h_after.recycles >= 1
        assert h_after.total_requests == 3

    asyncio.run(run())


def test_open_session_failure_while_connected_does_not_kill_sibling():
    async def run():
        sib_entered = asyncio.Event()
        sib_release = asyncio.Event()
        calls = [0]

        class SiblingSession(FakeSession):
            async def navigate(self, url: str, timeout_ms: int):
                sib_entered.set()
                await sib_release.wait()
                return await super().navigate(url, timeout_ms)

        class FlakyOpenEngine(FakeEngine):
            async def open_session(self, viewport):
                calls[0] += 1
                if calls[0] == 2:
                    raise RuntimeError("transient context failure")
                s = SiblingSession()
                self.sessions.append(s)
                return s

        engine = FlakyOpenEngine()
        settings = Settings(max_concurrent_browses=2, max_queue_depth=2, idle_shutdown_seconds=0)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        t_sib = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await sib_entered.wait()

        with pytest.raises(RuntimeError, match="transient context failure"):
            await manager.browse(BrowseRequest(url="https://example.com", actions=[]))

        # Browser must NOT have been stopped or restarted!
        assert engine.stopped == 0
        assert engine.started == 1
        assert engine.is_connected() is True

        sib_release.set()
        res_sib = await t_sib
        assert res_sib.ok is True
        h = manager.health(proxy_running=True)
        assert h.active_browses == 0
        assert h.queued_browses == 0

    asyncio.run(run())


def test_open_session_failure_when_disconnected_restarts_under_lock_once():
    async def run():
        calls = [0]

        class DisconnectOnceEngine(FakeEngine):
            async def open_session(self, viewport):
                calls[0] += 1
                if calls[0] == 1:
                    self.connected = False
                    raise RuntimeError("Target closed")
                s = FakeSession()
                self.sessions.append(s)
                return s

        engine = DisconnectOnceEngine()
        settings = Settings(max_concurrent_browses=2, max_queue_depth=2, idle_shutdown_seconds=0)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        res = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert res.ok is True
        assert engine.started == 2
        assert engine.stopped == 1
        assert manager.health(proxy_running=True).active_browses == 0
        assert manager.health(proxy_running=True).queued_browses == 0

    asyncio.run(run())


def test_cancelled_waiter_does_not_leak_semaphore_or_queue_count():
    async def run():
        gate = asyncio.Event()

        class BlockingSession(FakeSession):
            async def navigate(self, url: str, timeout_ms: int):
                await gate.wait()
                return await super().navigate(url, timeout_ms)

        class BlockingEngine(FakeEngine):
            async def open_session(self, viewport):
                s = BlockingSession()
                self.sessions.append(s)
                return s

        engine = BlockingEngine()
        settings = Settings(max_concurrent_browses=1, max_queue_depth=1, idle_shutdown_seconds=0)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        t1 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await asyncio.sleep(0.03)
        t2 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await asyncio.sleep(0.03)
        assert manager.health(proxy_running=True).queued_browses == 1

        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        assert manager.health(proxy_running=True).queued_browses == 0
        gate.set()
        assert (await t1).ok is True

        # Slot is fully usable again (no semaphore leak)
        r3 = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r3.ok is True
        assert manager.health(proxy_running=True).active_browses == 0
        assert manager.health(proxy_running=True).queued_browses == 0

    asyncio.run(run())


def test_shutdown_cancels_watcher_and_rejects_new_browses():
    async def run():
        engine = FakeEngine()
        settings = Settings(idle_shutdown_seconds=60)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            idle_poll_interval_s=0.05,
        )
        manager.start_background_tasks()
        watcher = manager._watcher_task
        assert watcher is not None and not watcher.done()

        await manager.shutdown()
        assert watcher.cancelled() or watcher.done()
        assert manager._watcher_task is None
        assert manager.health(proxy_running=True).state == "disconnected"
        assert manager.health(proxy_running=True).ok is False

        with pytest.raises(BrowserUnavailableError, match="shutting down"):
            await manager.browse(BrowseRequest(url="https://example.com", actions=[]))

    asyncio.run(run())


def test_lifecycle_disabled_when_thresholds_zero():
    async def run():
        now = [0.0]
        engine = FakeEngine()
        settings = Settings(
            idle_shutdown_seconds=0,
            max_requests_per_launch=0,
            max_browser_age_seconds=0,
            max_rss_mb=0,
        )
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            clock=lambda: now[0],
            rss_reader=lambda: 99999.0,
        )
        manager.start_background_tasks()
        assert manager._watcher_task is None

        for _ in range(3):
            now[0] += 10000.0
            res = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
            assert res.ok is True

        assert await manager.maybe_idle_shutdown() is False
        assert engine.started == 1
        assert engine.stopped == 0
        h = manager.health(proxy_running=True)
        assert h.state == "ready"
        assert h.idle_shutdowns == 0
        assert h.recycles == 0

    asyncio.run(run())


def test_concurrent_disconnected_open_session_restarts_once():
    async def run():
        first_failed = asyncio.Event()
        release_start = asyncio.Event()
        calls = [0]

        class SharedDisconnectEngine(FakeEngine):
            async def start(self, proxy_url: str):
                if self.started >= 1:
                    await release_start.wait()
                await super().start(proxy_url)

            async def open_session(self, viewport):
                calls[0] += 1
                if self.started == 1:
                    self.connected = False
                    first_failed.set()
                    raise RuntimeError("browser crashed")
                s = FakeSession()
                self.sessions.append(s)
                return s

        engine = SharedDisconnectEngine()
        settings = Settings(max_concurrent_browses=2, max_queue_depth=2, idle_shutdown_seconds=0)
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        # Warm launch first so both concurrent requests fail on the same dead browser
        await manager.startup()
        assert engine.started == 1

        t1 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        t2 = asyncio.create_task(manager.browse(BrowseRequest(url="https://example.com", actions=[])))
        await first_failed.wait()
        await asyncio.sleep(0.03)
        release_start.set()

        r1, r2 = await asyncio.gather(t1, t2)
        assert r1.ok is True
        assert r2.ok is True
        assert engine.started == 2
        assert engine.stopped == 1
        assert manager.health(proxy_running=True).active_browses == 0
        assert manager.health(proxy_running=True).queued_browses == 0

    asyncio.run(run())


def test_drain_wait_timeout_does_not_leak_queue_or_semaphore(monkeypatch):
    async def run():
        gate = asyncio.Event()

        class SlowSession(FakeSession):
            async def navigate(self, url: str, timeout_ms: int):
                await gate.wait()
                return await super().navigate(url, timeout_ms)

        class SlowEngine(FakeEngine):
            async def open_session(self, viewport):
                s = SlowSession()
                self.sessions.append(s)
                return s

        engine = SlowEngine()
        settings = Settings(
            max_concurrent_browses=1,
            max_queue_depth=2,
            max_requests_per_launch=1,
            idle_shutdown_seconds=0,
        )
        manager = BrowserManager(
            settings=settings,
            engine=engine,
            proxy_url_provider=lambda: "http://127.0.0.1:9999",
            rss_reader=lambda: 200.0,
        )

        # Simulate active drain barrier
        async with manager._queue_lock:
            manager._draining = True
            manager._drain_event.clear()

        orig_wait_for = asyncio.wait_for

        async def short_wait(aw, timeout):
            return await orig_wait_for(aw, timeout=min(timeout, 0.03))

        monkeypatch.setattr("app.browser.asyncio.wait_for", short_wait)
        with pytest.raises(QueueFullError):
            await manager.browse(BrowseRequest(url="https://example.com", actions=[]))

        assert manager.health(proxy_running=True).queued_browses == 0
        assert manager.health(proxy_running=True).active_browses == 0

        # Clear drain and verify slot is completely usable
        monkeypatch.setattr("app.browser.asyncio.wait_for", orig_wait_for)
        async with manager._queue_lock:
            manager._draining = False
            manager._drain_event.set()
        gate.set()

        r_ok = await manager.browse(BrowseRequest(url="https://example.com", actions=[]))
        assert r_ok.ok is True
        assert manager.health(proxy_running=True).queued_browses == 0
        assert manager.health(proxy_running=True).active_browses == 0

    asyncio.run(run())

