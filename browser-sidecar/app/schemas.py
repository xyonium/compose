"""Strict Pydantic v2 schemas for browser-sidecar."""

from __future__ import annotations

from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.security import validate_css_selector

ALLOWED_KEYS = Literal[
    "Escape",
    "PageDown",
    "PageUp",
    "ArrowDown",
    "ArrowUp",
    "Tab",
    "Home",
    "End",
]

ALLOWED_ARIA_ROLES = frozenset(
    {
        "alert",
        "alertdialog",
        "button",
        "cell",
        "checkbox",
        "combobox",
        "dialog",
        "gridcell",
        "heading",
        "img",
        "link",
        "listbox",
        "main",
        "menu",
        "menubar",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "navigation",
        "option",
        "radio",
        "region",
        "row",
        "search",
        "searchbox",
        "slider",
        "spinbutton",
        "switch",
        "tab",
        "tablist",
        "tabpanel",
        "textbox",
        "treeitem",
    }
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class ViewportSize(StrictModel):
    width: int = Field(..., ge=320, le=1920)
    height: int = Field(..., ge=320, le=1200)


class WaitAction(StrictModel):
    type: Literal["wait"] = "wait"
    ms: Optional[int] = Field(default=None, ge=100, le=15000)
    selector: Optional[str] = Field(default=None, min_length=1, max_length=500)
    state: Optional[Literal["visible", "attached", "hidden"]] = None

    @field_validator("selector")
    @classmethod
    def _check_selector(cls, v: Optional[str]) -> Optional[str]:
        return validate_css_selector(v) if v is not None else None

    @model_validator(mode="after")
    def _require_ms_or_selector(self) -> "WaitAction":
        if self.ms is None and self.selector is None:
            raise ValueError("wait action requires 'ms' or 'selector'")
        return self


class ScrollAction(StrictModel):
    type: Literal["scroll"] = "scroll"
    direction: Optional[Literal["down", "up"]] = None
    amount: Optional[int] = Field(default=None, ge=100, le=5000)
    to: Optional[Literal["top", "bottom"]] = None
    selector: Optional[str] = Field(default=None, min_length=1, max_length=500)

    @field_validator("selector")
    @classmethod
    def _check_selector(cls, v: Optional[str]) -> Optional[str]:
        return validate_css_selector(v) if v is not None else None

    @model_validator(mode="after")
    def _check_scroll_combination(self) -> "ScrollAction":
        if self.to is not None and (self.direction is not None or self.amount is not None):
            raise ValueError("scroll action cannot combine 'to' with 'direction' or 'amount'")
        return self


class ClickAction(StrictModel):
    type: Literal["click"] = "click"
    selector: Optional[str] = Field(default=None, min_length=1, max_length=500)
    text: Optional[str] = Field(default=None, min_length=1, max_length=200)
    role: Optional[str] = Field(default=None, min_length=1, max_length=64)
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    nth: Optional[int] = Field(default=None, ge=0, le=100)

    @field_validator("selector")
    @classmethod
    def _check_selector(cls, v: Optional[str]) -> Optional[str]:
        return validate_css_selector(v) if v is not None else None

    @field_validator("role")
    @classmethod
    def _check_role(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        lowered = v.strip().lower()
        if lowered not in ALLOWED_ARIA_ROLES:
            raise ValueError(f"Unsupported ARIA role: {v!r}")
        return lowered

    @model_validator(mode="after")
    def _require_locator(self) -> "ClickAction":
        if self.selector is None and self.text is None and self.role is None:
            raise ValueError("click action requires at least one of 'selector', 'text', or 'role'")
        return self


class PressAction(StrictModel):
    type: Literal["press"] = "press"
    key: ALLOWED_KEYS


class ScreenshotAction(StrictModel):
    type: Literal["screenshot"] = "screenshot"
    full_page: bool = False
    selector: Optional[str] = Field(default=None, min_length=1, max_length=500)
    format: Literal["jpeg", "png"] = "jpeg"

    @field_validator("selector")
    @classmethod
    def _check_selector(cls, v: Optional[str]) -> Optional[str]:
        return validate_css_selector(v) if v is not None else None

    @model_validator(mode="after")
    def _check_full_page_vs_selector(self) -> "ScreenshotAction":
        if self.full_page and self.selector is not None:
            raise ValueError("screenshot action cannot combine 'full_page=true' with 'selector'")
        return self


BrowseAction = Annotated[
    Union[WaitAction, ScrollAction, ClickAction, PressAction, ScreenshotAction],
    Field(discriminator="type"),
]


class BrowseRequest(StrictModel):
    url: str = Field(..., min_length=1, max_length=2048)
    actions: list[BrowseAction] = Field(
        default_factory=lambda: [ScreenshotAction()],
        max_length=10,
    )
    viewport: Union[Literal["desktop", "mobile"], ViewportSize] = "desktop"
    timeout_ms: int = Field(default=30000, ge=5000, le=60000)
    include_elements: bool = False
    text_mode: Literal["excerpt", "full"] = Field(
        default="excerpt",
        description=(
            "Visible text budget for text_excerpt: 'excerpt' uses MAX_TEXT_EXCERPT_BYTES "
            "(default 6144), 'full' uses MAX_TEXT_FULL_BYTES (default 24576)."
        ),
    )

    @model_validator(mode="after")
    def _check_screenshot_count(self) -> "BrowseRequest":
        shots = sum(1 for a in self.actions if isinstance(a, ScreenshotAction))
        if shots > 3:
            raise ValueError("At most 3 screenshot actions are allowed per request")
        return self

    def resolved_viewport(self) -> tuple[int, int]:
        if isinstance(self.viewport, ViewportSize):
            return (self.viewport.width, self.viewport.height)
        if self.viewport == "mobile":
            return (390, 844)
        return (1280, 800)


class StepResult(StrictModel):
    index: int
    type: str
    ok: bool
    duration_ms: int
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    scroll_y: Optional[int] = None
    scroll_height: Optional[int] = None
    candidates: Optional[int] = None


class ImageResult(StrictModel):
    index: int
    mime_type: Literal["image/jpeg", "image/png"]
    data_base64: str
    width: Optional[int] = None
    height: Optional[int] = None
    full_page: bool = False
    truncated: bool = False
    quality: Optional[int] = None


class ElementInfo(StrictModel):
    role: str
    name: str
    tag: str
    selector: str
    type: Optional[str] = None
    href: Optional[str] = None


class BrowseResponse(StrictModel):
    ok: bool
    final_url: Optional[str] = None
    status: Optional[int] = None
    title: Optional[str] = None
    scroll_y: int = 0
    scroll_height: int = 0
    steps: list[StepResult] = Field(default_factory=list)
    text_excerpt: str = ""
    engine_used: str = "playwright+chrome"
    images: list[ImageResult] = Field(default_factory=list)
    elements: Optional[list[ElementInfo]] = None
    dialogs: list[str] = Field(default_factory=list)
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class HealthResponse(StrictModel):
    ok: bool
    engine: str = "playwright+chrome"
    browser_version: Optional[str] = None
    state: Literal[
        "uninitialized",
        "idle",
        "ready",
        "launching",
        "recycling",
        "disconnected",
        "error",
    ]
    display_available: bool
    browser_available: Optional[bool] = None
    chrome_available: bool
    proxy_running: bool
    active_browses: int
    queued_browses: int
    requests_since_launch: int = 0
    total_requests: int = 0
    browser_uptime_s: Optional[int] = None
    rss_mb: Optional[float] = None
    idle_shutdowns: int = 0
    recycles: int = 0
    error: Optional[str] = None
