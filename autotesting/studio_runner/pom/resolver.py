"""Resolve an element to a live Playwright locator using its ordered locators (fallback chain).

Ported near-verbatim from the PSW UI Test Studio project (studio_runner/pom/resolver.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..locators import display_value, fmt, to_playwright
from .registry import ElementDef


# Is the element visible and on top at its centre (not under a popup's backdrop or another layer)?
_ON_TOP_JS = """e => {
  const r = e.getBoundingClientRect();
  if (!r.width || !r.height) return false;
  const x = Math.min(Math.max(r.left + r.width / 2, 0), innerWidth - 1), y = Math.min(Math.max(r.top + r.height / 2, 0), innerHeight - 1);
  if (r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) {
    for (let n = e.parentElement; n; n = n.parentElement)                  // off screen: judge by an open dialog instead
      if (n.getAttribute('role') === 'dialog' || n.getAttribute('aria-modal') === 'true') return true;
    return !document.querySelector('[role=dialog], [aria-modal=true]');
  }
  const hit = document.elementFromPoint(x, y);
  if (!hit) return false;
  if (hit === e || e.contains(hit) || (hit.contains(e) && hit !== document.body && hit !== document.documentElement)) return true;
  // covered by a part of its own small widget (react-select lays its typing box over the shown value): still reachable.
  // A popup's backdrop only meets the element far up the page, so it does not count.
  for (let n = e.parentElement, i = 0; n && i < 4 && n !== document.body; n = n.parentElement, i++)
    if (n.contains(hit)) return true;
  return false;
}"""


class ElementNotFound(Exception):
    def __init__(self, element: ElementDef, tried: list[str]):
        self.element, self.tried = element, tried
        super().__init__(f"Element '{element.path}' not found. Tried: " + "; ".join(tried))


@dataclass
class Resolved:
    locator: object
    index: int          # 1-based position of the locator that matched
    description: str    # e.g. 'Test ID: btn-send'
    skipped: list = field(default_factory=list)   # the locators tried before it: [{"n", "locator", "reason"}]

    @property
    def fallback(self) -> bool:
        return self.index > 1


class Resolver:
    def __init__(self, page, per_locator_timeout_ms: int = 3000):
        self.page = page
        self.timeout = per_locator_timeout_ms

    def resolve(self, el: ElementDef, params: dict | None = None) -> Resolved:
        tried: list[str] = []
        n = len(el.locators)
        per = self.timeout if n <= 3 else max(800, int(self.timeout * 3 / n))   # many fallbacks: wait less on each
        skipped: list[dict] = []
        for i, l in enumerate(el.locators, start=1):
            desc = f"{l.strategy}: {display_value(l.strategy, fmt(l.value, params))}"
            wait = per * (2 if i == n else 1)
            loc = None
            try:
                loc = to_playwright(self.page, l.strategy, l.value, params)
                # first locators get a short wait; the last gets a longer one
                loc.first.wait_for(state="attached", timeout=wait)
                return Resolved(self._on_top(loc), i, desc, skipped)
            except Exception as error:  # noqa: BLE001  (any problem with one locator means: try the next one)
                tried.append(f"#{i} {desc}")
                skipped.append({"n": i, "locator": desc, "reason": self._why(loc, error, wait)})
        raise ElementNotFound(el, tried)

    @staticmethod
    def _on_top(loc):
        """One locator, several matches (text "Inactive" is both the badge in the table and the value in an open popup):
        use the one a person can reach -- the first that is not covered by something else, such as a popup's backdrop.
        One match, or none of them reachable: the first, as before."""
        try:
            n = loc.count()
        except Exception:  # noqa: BLE001
            return loc.first
        if n <= 1:
            return loc.first
        for k in range(min(n, 20)):
            try:
                if loc.nth(k).evaluate(_ON_TOP_JS):
                    return loc.nth(k)
            except Exception:  # noqa: BLE001
                continue
        return loc.first

    @staticmethod
    def _why(loc, error, wait_ms: int) -> str:
        """Why a locator was passed over, in plain words (shown when a step used a fallback)."""
        if loc is None:
            return "The locator could not be used: " + (str(error).strip().splitlines() or ["unknown error"])[0][:200]
        try:
            if loc.count() == 0:
                return f"Nothing on the page matched it within {wait_ms / 1000:g} s. The page has probably changed."
        except Exception:  # noqa: BLE001
            pass
        first = (str(error).strip().splitlines() or [""])[0]
        if "Timeout" in first or "timeout" in first:
            return f"The element did not appear within {wait_ms / 1000:g} s."
        return "It could not be used: " + first[:200]
