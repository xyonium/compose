import pytest
from pydantic import ValidationError

from app.schemas import BrowseRequest, ScreenshotAction


class TestBrowseRequestSchema:
    def test_defaults(self) -> None:
        req = BrowseRequest(url="https://example.com")
        assert req.viewport == "desktop"
        assert req.resolved_viewport() == (1280, 800)
        assert req.timeout_ms == 30000
        assert req.include_elements is False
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
