import pytest
from pydantic import ValidationError

from app.config import Settings
from app.schemas import BrowseRequest, BrowseResponse, ScreenshotAction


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
