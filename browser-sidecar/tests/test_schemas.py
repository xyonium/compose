import pytest
from pydantic import ValidationError

from app.config import Settings
from app.schemas import BrowseRequest, BrowseResponse, HealthResponse, ScreenshotAction


class TestBrowseRequestSchema:
    def test_defaults(self) -> None:
        req = BrowseRequest(url="https://example.com")
        assert req.viewport == "desktop"
        assert req.resolved_viewport() == (1280, 800)
        assert req.timeout_ms == 30000
        assert req.include_elements is False
        assert req.text_mode == "excerpt"
        assert len(req.actions) == 1
        assert isinstance(req.actions[0], ScreenshotAction)
        assert req.actions[0].format == "jpeg"
        assert req.actions[0].full_page is False

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", proxy="http://evil:8080")
        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "screenshot", "quality": 100}],
            )

    def test_viewport_options_and_bounds(self) -> None:
        assert BrowseRequest(url="https://example.com", viewport="mobile").resolved_viewport() == (390, 844)
        assert BrowseRequest(
            url="https://example.com",
            viewport={"width": 800, "height": 600},
        ).resolved_viewport() == (800, 600)

        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", viewport={"width": 319, "height": 600})
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", viewport={"width": 1921, "height": 600})
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", viewport={"width": 600, "height": 1201})

    def test_timeout_bounds(self) -> None:
        assert BrowseRequest(url="https://example.com", timeout_ms=5000).timeout_ms == 5000
        assert BrowseRequest(url="https://example.com", timeout_ms=60000).timeout_ms == 60000
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", timeout_ms=4999)
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", timeout_ms=60001)

    def test_max_actions_and_max_screenshots(self) -> None:
        ok_actions = [{"type": "wait", "ms": 100}] * 10
        assert len(BrowseRequest(url="https://example.com", actions=ok_actions).actions) == 10

        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "wait", "ms": 100}] * 11)

        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "screenshot"}] * 4,
            )

        assert (
            len(
                BrowseRequest(
                    url="https://example.com",
                    actions=[{"type": "screenshot"}] * 3,
                ).actions
            )
            == 3
        )

    def test_empty_actions_allowed(self) -> None:
        req = BrowseRequest(url="https://example.com", actions=[])
        assert req.actions == []
        req_full = BrowseRequest(url="https://example.com", actions=[], text_mode="full")
        assert req_full.actions == []
        assert req_full.text_mode == "full"

    def test_text_mode_validation(self) -> None:
        assert BrowseRequest(url="https://example.com").text_mode == "excerpt"
        assert BrowseRequest(url="https://example.com", text_mode="excerpt").text_mode == "excerpt"
        assert BrowseRequest(url="https://example.com", text_mode="full").text_mode == "full"
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", text_mode="summary")

    def test_browse_response_engine_used_default(self) -> None:
        resp = BrowseResponse(ok=True)
        assert resp.engine_used == "playwright+chrome"
        resp_custom = BrowseResponse(ok=True, engine_used="custom-engine")
        assert resp_custom.engine_used == "custom-engine"

    def test_wait_action_validation(self) -> None:
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "wait"}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "wait", "ms": 99}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "wait", "ms": 15001}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "wait", "selector": "js=1"}])

        req = BrowseRequest(
            url="https://example.com",
            actions=[{"type": "wait", "selector": ".loaded"}],
        )
        assert req.actions[0].state is None  # runtime defaults to visible

    def test_scroll_action_validation(self) -> None:
        req = BrowseRequest(url="https://example.com", actions=[{"type": "scroll"}])
        assert req.actions[0].direction is None

        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "scroll", "amount": 50}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "scroll", "amount": 5001}])
        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "scroll", "to": "bottom", "direction": "up"}],
            )
        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "scroll", "selector": "xpath=//div"}],
            )

    def test_click_action_validation(self) -> None:
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "click"}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "click", "name": "OnlyName"}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "click", "selector": "text=Go"}])
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "click", "role": "invalid_role"}])

        req = BrowseRequest(
            url="https://example.com",
            actions=[{"type": "click", "role": "button", "name": "Submit", "nth": 0}],
        )
        assert req.actions[0].role == "button"

    def test_press_action_enum(self) -> None:
        for key in ("Escape", "PageDown", "PageUp", "ArrowDown", "ArrowUp", "Tab", "Home", "End"):
            req = BrowseRequest(url="https://example.com", actions=[{"type": "press", "key": key}])
            assert req.actions[0].key == key

        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "press", "key": "Enter"}])

    def test_screenshot_action_validation(self) -> None:
        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "screenshot", "full_page": True, "selector": ".box"}],
            )
        with pytest.raises(ValidationError):
            BrowseRequest(
                url="https://example.com",
                actions=[{"type": "screenshot", "format": "webp"}],
            )

    def test_disallowed_js_eval_action(self) -> None:
        with pytest.raises(ValidationError):
            BrowseRequest(url="https://example.com", actions=[{"type": "eval", "script": "1+1"}])


class TestTextConfig:
    def test_text_limit_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MAX_TEXT_EXCERPT_BYTES", raising=False)
        monkeypatch.delenv("MAX_TEXT_FULL_BYTES", raising=False)
        cfg = Settings.from_env()
        assert cfg.max_text_excerpt_bytes == 6144
        assert cfg.max_text_full_bytes == 24576

    def test_max_text_full_bytes_env_and_bounds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MAX_TEXT_FULL_BYTES", "6144")
        assert Settings.from_env().max_text_full_bytes == 6144

        monkeypatch.setenv("MAX_TEXT_FULL_BYTES", "65536")
        assert Settings.from_env().max_text_full_bytes == 65536

        monkeypatch.setenv("MAX_TEXT_FULL_BYTES", "6143")
        with pytest.raises(ValueError):
            Settings.from_env()

        monkeypatch.setenv("MAX_TEXT_FULL_BYTES", "65537")
        with pytest.raises(ValueError):
            Settings.from_env()


class TestLifecycleConfigAndHealthSchema:
    def test_lifecycle_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in (
            "BROWSER_ENGINE",
            "IDLE_SHUTDOWN_SECONDS",
            "MAX_REQUESTS_PER_LAUNCH",
            "MAX_BROWSER_AGE_SECONDS",
            "BROWSER_MAX_RSS_MB",
        ):
            monkeypatch.delenv(key, raising=False)
        cfg = Settings.from_env()
        assert cfg.browser_engine == "chrome"
        assert cfg.idle_shutdown_seconds == 300
        assert cfg.max_requests_per_launch == 150
        assert cfg.max_browser_age_seconds == 3600
        assert cfg.max_rss_mb == 1400

    def test_browser_engine_validation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BROWSER_ENGINE", "  Chrome  ")
        assert Settings.from_env().browser_engine == "chrome"

        monkeypatch.setenv("BROWSER_ENGINE", "firefox")
        with pytest.raises(ValueError, match="BROWSER_ENGINE"):
            Settings.from_env()

        with pytest.raises(ValueError, match="browser_engine"):
            Settings(browser_engine="unknown")

    @pytest.mark.parametrize(
        ("env_name", "attr", "min_val", "max_val"),
        [
            ("IDLE_SHUTDOWN_SECONDS", "idle_shutdown_seconds", 0, 86400),
            ("MAX_REQUESTS_PER_LAUNCH", "max_requests_per_launch", 0, 100000),
            ("MAX_BROWSER_AGE_SECONDS", "max_browser_age_seconds", 0, 604800),
            ("BROWSER_MAX_RSS_MB", "max_rss_mb", 0, 100000),
        ],
    )
    def test_lifecycle_int_bounds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_name: str,
        attr: str,
        min_val: int,
        max_val: int,
    ) -> None:
        monkeypatch.setenv(env_name, str(min_val))
        assert getattr(Settings.from_env(), attr) == min_val

        monkeypatch.setenv(env_name, str(max_val))
        assert getattr(Settings.from_env(), attr) == max_val

        monkeypatch.setenv(env_name, str(min_val - 1))
        with pytest.raises(ValueError):
            Settings.from_env()

        monkeypatch.setenv(env_name, str(max_val + 1))
        with pytest.raises(ValueError):
            Settings.from_env()

    def test_health_response_lifecycle_fields_and_states(self) -> None:
        for state in ("uninitialized", "idle", "ready", "launching", "recycling", "disconnected", "error"):
            h = HealthResponse(
                ok=state in ("uninitialized", "idle", "ready", "launching", "recycling"),
                engine="playwright+chrome",
                state=state,
                display_available=True,
                chrome_available=True,
                proxy_running=True,
                active_browses=0,
                queued_browses=0,
            )
            assert h.state == state
            assert h.requests_since_launch == 0
            assert h.total_requests == 0
            assert h.browser_uptime_s is None
            assert h.rss_mb is None
            assert h.idle_shutdowns == 0
            assert h.recycles == 0

        h_custom = HealthResponse(
            ok=True,
            engine="playwright+chrome",
            state="ready",
            display_available=True,
            chrome_available=True,
            proxy_running=True,
            active_browses=1,
            queued_browses=2,
            requests_since_launch=12,
            total_requests=99,
            browser_uptime_s=45,
            rss_mb=312.5,
            idle_shutdowns=3,
            recycles=2,
        )
        assert h_custom.requests_since_launch == 12
        assert h_custom.total_requests == 99
        assert h_custom.browser_uptime_s == 45
        assert h_custom.rss_mb == 312.5
        assert h_custom.idle_shutdowns == 3
        assert h_custom.recycles == 2

        h_future_engine = HealthResponse(
            ok=True,
            engine="camoucat",
            state="idle",
            display_available=True,
            browser_available=True,
            chrome_available=True,
            proxy_running=True,
            active_browses=0,
            queued_browses=0,
        )
        assert h_future_engine.engine == "camoucat"
        assert h_future_engine.browser_available is True
