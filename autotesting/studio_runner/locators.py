"""Locator strategies: turn (strategy, value) into Playwright locators, and into readable code.

Ported near-verbatim from the PSW UI Test Studio project (studio_runner/locators.py) — pure
Python + Playwright, no Django imports, so it carries over as-is.
"""
from __future__ import annotations

import re

STRATEGY_LABELS = {"testid": "Test ID", "role": "Role", "label": "Label", "placeholder": "Placeholder", "title": "Title",
                   "alt": "Alt text", "text": "Text", "css": "CSS", "xpath": "XPath"}


def fmt(value: str, params: dict | None) -> str:
    """Fill {param} placeholders used by dynamic locators."""
    if not params:
        return value
    for k, v in params.items():
        value = value.replace("{" + k + "}", str(v))
    return value


def to_playwright(page, strategy: str, value: str, params: dict | None = None):
    value = fmt(value, params)
    if strategy == "testid":
        return page.get_by_test_id(value)
    if strategy == "role":
        role, _, name = value.partition("|")
        return page.get_by_role(role, name=name, exact=True) if name else page.get_by_role(role)
    if strategy == "label":
        return page.get_by_label(value, exact=True)
    if strategy == "placeholder":
        return page.get_by_placeholder(value, exact=True)
    if strategy == "title":
        return page.get_by_title(value, exact=True)
    if strategy == "alt":
        return page.get_by_alt_text(value, exact=True)
    if strategy == "text":
        return page.get_by_text(value, exact=True)
    if strategy == "css":
        return page.locator(value)
    if strategy == "xpath":
        return page.locator("xpath=" + value)
    raise ValueError(f"Unknown locator strategy: {strategy}")


def to_code(strategy: str, value: str) -> str:
    """Playwright (Python) code for display / copy."""
    q = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'  # noqa: E731
    if strategy == "testid":
        return f"page.get_by_test_id({q(value)})"
    if strategy == "role":
        role, _, name = value.partition("|")
        return f"page.get_by_role({q(role)}, name={q(name)}, exact=True)" if name else f"page.get_by_role({q(role)})"
    if strategy == "label":
        return f"page.get_by_label({q(value)}, exact=True)"
    if strategy == "placeholder":
        return f"page.get_by_placeholder({q(value)}, exact=True)"
    if strategy == "title":
        return f"page.get_by_title({q(value)}, exact=True)"
    if strategy == "alt":
        return f"page.get_by_alt_text({q(value)}, exact=True)"
    if strategy == "text":
        return f"page.get_by_text({q(value)}, exact=True)"
    if strategy == "css":
        return f"page.locator({q(value)})"
    return f"page.locator({q('xpath=' + value)})"


def display_value(strategy: str, value: str) -> str:
    if strategy == "role":
        role, _, name = value.partition("|")
        return f"{role} {name}".strip()
    return value


def parse_display(strategy: str, text: str) -> str:
    """Inverse of display_value for the Edit element form ('button Send' -> 'button|Send')."""
    if strategy == "role":
        m = re.match(r"^(\S+)\s+(.+)$", text.strip())
        return f"{m.group(1)}|{m.group(2)}" if m else text.strip()
    return text.strip()
