"""Environment-driven configuration for browser-sidecar."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean environment value: {value!r}")


def _parse_int(value: str | None, default: int, *, minimum: int, maximum: int) -> int:
    if value is None or value.strip() == "":
        return default
    parsed = int(value.strip())
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"Value {parsed} outside allowed range [{minimum}, {maximum}]")
    return parsed


def _parse_ports(value: str | None, default: frozenset[int]) -> frozenset[int]:
    if value is None or value.strip() == "":
        return default
    ports: set[int] = set()
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        port = int(item)
        if port < 1 or port > 65535:
            raise ValueError(f"Port {port} outside allowed range [1, 65535]")
        ports.add(port)
    if not ports:
        raise ValueError("ALLOWED_PORTS must contain at least one valid port")
    return frozenset(ports)


@dataclass(frozen=True)
class Settings:
    max_concurrent_browses: int = 2
    max_queue_depth: int = 4
    allowed_ports: frozenset[int] = field(default_factory=lambda: frozenset({80, 443}))
    browser_timeout_ms: int = 60000
    max_screenshots: int = 3
    max_image_bytes: int = 1_500_000
    max_total_image_bytes: int = 4_000_000
    max_full_page_height: int = 10_000
    max_text_excerpt_bytes: int = 6144
    max_text_full_bytes: int = 24576
    max_elements: int = 30
    chrome_no_sandbox: bool = True
    chrome_channel: str = "chrome"
    display: str | None = field(default_factory=lambda: os.getenv("DISPLAY"))

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            max_concurrent_browses=_parse_int(
                os.getenv("MAX_CONCURRENT_BROWSES"), 2, minimum=1, maximum=16
            ),
            max_queue_depth=_parse_int(
                os.getenv("MAX_QUEUE_DEPTH"), 4, minimum=0, maximum=100
            ),
            allowed_ports=_parse_ports(os.getenv("ALLOWED_PORTS"), frozenset({80, 443})),
            browser_timeout_ms=_parse_int(
                os.getenv("BROWSER_TIMEOUT_MS"), 60000, minimum=5000, maximum=120000
            ),
            max_screenshots=_parse_int(
                os.getenv("MAX_SCREENSHOTS"), 3, minimum=1, maximum=10
            ),
            max_image_bytes=_parse_int(
                os.getenv("MAX_IMAGE_BYTES"), 1_500_000, minimum=50_000, maximum=10_000_000
            ),
            max_total_image_bytes=_parse_int(
                os.getenv("MAX_TOTAL_IMAGE_BYTES"),
                4_000_000,
                minimum=100_000,
                maximum=20_000_000,
            ),
            max_full_page_height=_parse_int(
                os.getenv("MAX_FULL_PAGE_HEIGHT"), 10_000, minimum=800, maximum=30_000
            ),
            max_text_excerpt_bytes=_parse_int(
                os.getenv("MAX_TEXT_EXCERPT_BYTES"), 6144, minimum=512, maximum=32768
            ),
            max_text_full_bytes=_parse_int(
                os.getenv("MAX_TEXT_FULL_BYTES"), 24576, minimum=6144, maximum=65536
            ),
            max_elements=_parse_int(
                os.getenv("MAX_ELEMENTS"), 30, minimum=1, maximum=100
            ),
            chrome_no_sandbox=_parse_bool(os.getenv("CHROME_NO_SANDBOX"), True),
            chrome_channel="chrome",
            display=os.getenv("DISPLAY"),
        )
