"""Compact visible interactive element discovery and text truncation helpers."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from app.schemas import ElementInfo
from app.security import InvalidSelectorError, validate_css_selector

_WS_RE = re.compile(r"\s+")
_MAX_NAME_LEN = 120
_MAX_HREF_LEN = 160

# Internal read-only DOM extraction script (never exposed to callers).
EXTRACT_ELEMENTS_JS = """
(limit) => {
  const selector = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'select',
    'textarea',
    'summary',
    '[role="button"]',
    '[role="link"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="combobox"]',
    '[role="tab"]',
    '[role="switch"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="textbox"]',
    '[role="searchbox"]',
    '[contenteditable="true"]'
  ].join(',');

  const cssEscape = (val) => {
    if (window.CSS && typeof window.CSS.escape === 'function') {
      return window.CSS.escape(val);
    }
    return String(val).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\\\' + c);
  };

  const implicitRole = (el) => {
    const tag = el.tagName.toLowerCase();
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.toLowerCase();
    if (tag === 'a' && el.hasAttribute('href')) return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
      if (t === 'search') return 'searchbox';
      return 'textbox';
    }
    return 'generic';
  };

  const safeHint = (el) => {
    const tag = el.tagName.toLowerCase();
    if (el.id && document.querySelectorAll('#' + cssEscape(el.id)).length === 1) {
      return '#' + cssEscape(el.id);
    }
    const name = el.getAttribute('name');
    if (name && /^[a-zA-Z0-9_.-]{1,40}$/.test(name)) {
      const s = `${tag}[name="${name}"]`;
      if (document.querySelectorAll(s).length === 1) return s;
    }
    const aria = el.getAttribute('aria-label');
    if (aria && aria.length <= 40 && !aria.includes('"') && !aria.includes('\\\\')) {
      const s = `${tag}[aria-label="${aria}"]`;
      if (document.querySelectorAll(s).length === 1) return s;
    }
    const testId = el.getAttribute('data-testid');
    if (testId && /^[a-zA-Z0-9_.-]{1,50}$/.test(testId)) {
      const s = `[data-testid="${testId}"]`;
      if (document.querySelectorAll(s).length === 1) return s;
    }
    return tag;
  };

  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
    if (parseFloat(style.opacity || '1') === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 2 && rect.height >= 2;
  };

  const out = [];
  const nodes = document.querySelectorAll(selector);
  for (const el of nodes) {
    if (out.length >= limit * 2) break;
    if (!isVisible(el)) continue;
    const tag = el.tagName.toLowerCase();
    const role = implicitRole(el);
    const name = (
      el.getAttribute('aria-label') ||
      el.getAttribute('title') ||
      el.getAttribute('placeholder') ||
      (tag === 'input' ? el.value : '') ||
      el.innerText ||
      el.textContent ||
      ''
    ).trim();
    if (!name && tag !== 'input' && tag !== 'textarea' && tag !== 'select') continue;
    out.push({
      role,
      name,
      tag,
      selector: safeHint(el),
      type: tag === 'input' ? (el.getAttribute('type') || 'text') : null,
      href: tag === 'a' ? (el.getAttribute('href') || null) : null,
    });
  }
  return out;
}
"""


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _sanitize_href(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    parsed = urlsplit(val)
    if parsed.scheme:
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
    if len(val) > _MAX_HREF_LEN:
        val = val[:_MAX_HREF_LEN]
    return val


def compact_elements(raw_items: list[dict[str, Any]], *, limit: int = 30) -> list[ElementInfo]:
    """Normalize, sanitize, and bound raw DOM element entries."""
    items: list[ElementInfo] = []
    for raw in raw_items:
        if len(items) >= limit:
            break
        if not isinstance(raw, dict):
            continue
        tag = str(raw.get("tag") or "").strip().lower()[:32]
        if not tag:
            continue
        role = str(raw.get("role") or "generic").strip().lower()[:32]
        name = _collapse_ws(str(raw.get("name") or ""))[:_MAX_NAME_LEN]
        if not name and tag not in ("input", "textarea", "select"):
            continue
        raw_selector = raw.get("selector")
        selector = ""
        if isinstance(raw_selector, str) and raw_selector.strip():
            try:
                selector = validate_css_selector(raw_selector)
            except InvalidSelectorError:
                selector = ""
        raw_type = raw.get("type")
        el_type = str(raw_type).strip().lower()[:24] if isinstance(raw_type, str) and raw_type.strip() else None
        href = _sanitize_href(raw.get("href")) if tag == "a" else None
        items.append(
            ElementInfo(
                role=role,
                name=name,
                tag=tag,
                selector=selector,
                type=el_type,
                href=href,
            )
        )
    return items


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text cleanly at a UTF-8 character boundary."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")
