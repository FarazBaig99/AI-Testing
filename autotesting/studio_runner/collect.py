"""Find interactive elements on a live page and build validated locators for them.

Ported near-verbatim from the PSW UI Test Studio project (studio_runner/collect.py) — pure
Python + Playwright, no Django imports, so it carries over as-is.
"""
from __future__ import annotations

import re
from typing import Any

from .locators import to_playwright

_COMMON_JS = r"""
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const implicitRole = e => {
    const r = e.getAttribute('role'); if (r) return r;
    const t = e.tagName.toLowerCase(), ty = (e.getAttribute('type') || 'text').toLowerCase();
    if (t === 'button') return 'button';
    if (t === 'a') return 'link';
    if (t === 'select') return 'combobox';
    if (t === 'textarea') return 'textbox';
    if (t === 'input') {
      if (['button','submit','reset'].includes(ty)) return 'button';
      if (ty === 'checkbox') return 'checkbox';
      if (ty === 'radio') return 'radio';
      if (ty === 'range') return 'slider';
      return 'textbox';
    }
    return '';
  };
  const labelOf = e => {
    if (e.labels && e.labels.length) return txt(e.labels[0].textContent);
    const id = e.id; if (id) { const l = document.querySelector('label[for="' + CSS.escape(id) + '"]'); if (l) return txt(l.textContent); }
    const p = e.closest('label'); if (p) return txt(p.textContent);
    return '';
  };
  const xpath = e => {
    const parts = [];
    for (; e && e.nodeType === 1; e = e.parentNode) {
      let i = 1; for (let s = e.previousElementSibling; s; s = s.previousElementSibling) if (s.tagName === e.tagName) i++;
      parts.unshift(e.tagName.toLowerCase() + '[' + i + ']');
    }
    return '/' + parts.join('/');
  };
  const describe = (e, idx) => {
    const tag = e.tagName.toLowerCase(), r = e.getBoundingClientRect();
    const data = {};
    for (const a of e.attributes) {
      if (a.name.startsWith('data-') && !a.name.startsWith('data-studio') && !['data-testid', 'data-test', 'data-qa', 'data-test-id'].includes(a.name)
          && a.value && a.value.length <= 60 && Object.keys(data).length < 4) data[a.name] = a.value;
    }
    // A short, value-free HTML snippet so a person can recognise the element (never includes typed values).
    let snippet = '';
    try {
      const sh = e.cloneNode(false);
      [...sh.attributes].forEach(a => { if (a.name === 'value' || a.name.startsWith('data-studio')) sh.removeAttribute(a.name); });
      if (!['input', 'textarea', 'select'].includes(tag)) sh.textContent = txt(e.innerText).slice(0, 40);
      snippet = sh.outerHTML.slice(0, 220);
    } catch (err) {}
    return {
      idx, tag, type: (e.getAttribute('type') || '').toLowerCase(), role: implicitRole(e),
      id: e.id || '', name: e.getAttribute('name') || '',
      testid: e.getAttribute('data-testid') || '',
      altid: e.getAttribute('data-test') || e.getAttribute('data-qa') || e.getAttribute('data-test-id') || '',
      altattr: e.hasAttribute('data-test') ? 'data-test' : e.hasAttribute('data-qa') ? 'data-qa' : e.hasAttribute('data-test-id') ? 'data-test-id' : '',
      aria: e.getAttribute('aria-label') || '', placeholder: e.getAttribute('placeholder') || '',
      title: e.getAttribute('title') || '', alt: e.getAttribute('alt') || '',
      href: tag === 'a' ? (e.getAttribute('href') || '') : '',
      cls: [...e.classList].slice(0, 8), data,
      valueAttr: (tag === 'input' && ['button', 'submit', 'reset'].includes((e.getAttribute('type') || '').toLowerCase())) ? (e.getAttribute('value') || '') : '',
      // Never read what is typed into / selected in a field (prefilled values can be personal data); only buttons
      // and other non-field elements contribute their visible text.
      nav: !!e.closest('nav, aside, header, [role=navigation], [class*=sidebar], [class*=Sidebar], [class*=menu], [class*=Menu], [class*=navbar]'),
      label: labelOf(e), xpath: xpath(e),
      text: txt(['input', 'textarea', 'select'].includes(tag)
                ? (tag === 'input' && ['button', 'submit', 'reset'].includes((e.getAttribute('type') || '').toLowerCase()) ? e.value : '')
                : e.innerText),
      snippet,
      box: {x: Math.round(r.left + window.scrollX), y: Math.round(r.top + window.scrollY), w: Math.round(r.width), h: Math.round(r.height)},
    };
  };
"""

# data-* attributes that frameworks put on MANY elements to describe their state, not which element it is. A locator built from
# one of them matches every link / every open menu..., so it is never used (React Router: data-discover="true" on every <Link>).
_STATE_ATTRS = {"data-discover", "data-state", "data-headlessui-state", "data-active", "data-selected", "data-open", "data-closed", "data-orientation",
                "data-highlighted", "data-disabled", "data-focus", "data-focused", "data-focus-visible", "data-focus-visible-added", "data-hover", "data-hovered",
                "data-pressed", "data-side", "data-align", "data-checked", "data-placement", "data-theme", "data-reactroot", "data-expanded", "data-loading",
                "data-visible", "data-invalid", "data-readonly", "data-required", "data-index", "data-value"}
_STATE_VALUES = {"true", "false", "on", "off", "open", "closed", "active", "inactive", "checked", "unchecked", "selected", "visible", "hidden",
                 "horizontal", "vertical", "top", "bottom", "left", "right", "start", "end", "center", "light", "dark", "yes", "no"}


def is_state_attr(name: str, value: str) -> bool:
    n, v = (name or "").lower(), (value or "").strip().lower()
    return (n in _STATE_ATTRS or n.startswith(("data-radix", "data-v-", "data-rr-", "data-popper", "data-sentry", "data-react", "data-headlessui"))
            or v in _STATE_VALUES)


SELECTOR = ("button, input:not([type=hidden]), select, textarea, a[href], "
            "[role=button], [role=link], [role=checkbox], [role=radio]")

COLLECT_JS = "() => {" + _COMMON_JS + "const out = []; document.querySelectorAll(" + repr(SELECTOR) + ").forEach((e, i) => { if (vis(e)) out.push(describe(e, i)); }); return out; }"

# Used with element_handle.evaluate(INFO_JS) / locator.evaluate(INFO_JS) to describe one element.
INFO_JS = "(e) => {" + _COMMON_JS + "return describe(e, 0); }"
INTERACTIVE_SELECTOR = SELECTOR

_DYNAMIC_ID = re.compile(r"(\d{4,}|[0-9a-f]{8,}|:r\w+:|ember\d+|react-select)", re.I)


def is_dynamic(value: str) -> bool:
    return bool(_DYNAMIC_ID.search(value or ""))


def element_type(info: dict) -> str:
    t, ty, role = info["tag"], info["type"], info["role"]
    if t == "select":
        return "Dropdown"
    if t == "textarea":
        return "Text area"
    if role == "checkbox":
        return "Checkbox"
    if role == "radio":
        return "Radio"
    if role == "button":
        return "Button"
    if role == "link":
        return "Link"
    if t == "input":
        return "Text box"
    return "Other"


def humanize(s: str) -> str:
    s = re.sub(r"[_\-]+", " ", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s).strip()
    return (s[:1].upper() + s[1:]) if s else s


def element_name(info: dict) -> str:
    for key in ("label", "aria", "text", "placeholder", "alt", "title"):
        v = (info.get(key) or "").strip()
        if v and len(v) <= 60:
            return v.rstrip(":*").strip() or v
    for key in ("name", "id", "testid", "altid"):
        v = info.get(key) or ""
        if v and not is_dynamic(v):
            return humanize(v)
    return f"{element_type(info)} {info['idx'] + 1}"


def fingerprint(info: dict) -> dict:
    fp = {k: info.get(k, "") for k in ("tag", "type", "role", "name", "label", "aria", "placeholder", "text", "id")}
    fp["nav"] = bool(info.get("nav"))
    return fp


_STABLE_CLASS = re.compile(r"^[A-Za-z][\w-]{1,30}$")


def _stable_classes(classes) -> list[str]:
    """Class names that look hand-written (not generated like css-1x2y3z / sc-abc / jss123)."""
    return [c for c in (classes or []) if _STABLE_CLASS.match(c) and not re.search(r"\d{3,}", c)
            and not re.match(r"^(css|sc|jss|emotion|svelte|ng|mui)-", c, re.I) and not is_dynamic(c)]


def _cq(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"')       # value inside a CSS [attr="..."]


def _xq(v: str) -> str | None:
    """XPath string literal, or None when the text has both kinds of quote."""
    if '"' not in v:
        return f'"{v}"'
    if "'" not in v:
        return f"'{v}'"
    return None


def candidates(info: dict) -> list[tuple[str, str]]:
    """Every sensible way to find the element, best first. All of them are tested on the live page later.

    Order: test ids > accessible role/label > visible text-like attributes > css (id, name, aria, href, classes) >
    relative xpath > absolute xpath. Having several different kinds lets the runner fall back when one breaks.
    """
    g = info.get
    tag, text = g("tag", ""), g("text", "")
    c: list[tuple[str, str]] = []
    if g("testid"):
        c.append(("testid", info["testid"]))
    if g("altid"):
        c.append(("css", f'[{info["altattr"]}="{_cq(info["altid"])}"]'))
    for k, v in (g("data") or {}).items():                         # other data-* attributes (data-cy, data-automation-id ...)
        if v and not is_dynamic(v) and not is_state_attr(k, v):
            c.append(("css", f'[{k}="{_cq(v)}"]'))
    acc_name = g("aria") or g("label") or (text if g("role") in ("button", "link") else "")
    if g("role") and acc_name:
        c.append(("role", f'{info["role"]}|{acc_name}'))
    if g("label"):
        c.append(("label", info["label"]))
    if g("placeholder"):
        c.append(("placeholder", info["placeholder"]))
    if g("title"):
        c.append(("title", info["title"]))
    if g("alt"):
        c.append(("alt", info["alt"]))
    if text and g("role") in ("button", "link") and len(text) <= 80:
        c.append(("text", text))
    elif text and len(text) <= 40 and tag not in ("input", "textarea", "select"):
        c.append(("text", text))
    if g("id") and not is_dynamic(info["id"]):
        c.append(("css", f'#{info["id"]}' if re.match(r"^[A-Za-z][\w-]*$", info["id"]) else f'[id="{_cq(info["id"])}"]'))
    if g("name") and not is_dynamic(info["name"]):
        c.append(("css", f'{tag}[name="{_cq(info["name"])}"]'))
    if g("aria"):
        c.append(("css", f'{tag}[aria-label="{_cq(info["aria"])}"]'))
    if g("href") and len(info["href"]) <= 100 and not is_dynamic(info["href"]) and not info["href"].startswith(("javascript:", "#")):
        c.append(("css", f'a[href="{_cq(info["href"])}"]'))
    if g("valueAttr"):
        c.append(("css", f'input[type="{info.get("type") or "submit"}"][value="{_cq(info["valueAttr"])}"]'))
    if g("type") and tag == "input" and g("name"):
        c.append(("css", f'input[type="{info["type"]}"][name="{_cq(info["name"])}"]'))
    classes = _stable_classes(g("cls"))
    if classes:
        c.append(("css", f"{tag}.{classes[0]}"))
        if len(classes) > 1:
            c.append(("css", f"{tag}.{classes[0]}.{classes[1]}"))
    # relative XPath
    if text and len(text) <= 60 and tag not in ("input", "textarea", "select") and _xq(text):
        c.append(("xpath", f"//{tag}[normalize-space(.)={_xq(text)}]"))
    for attr in ("placeholder", "name", "title", "aria-label"):
        v = g("aria" if attr == "aria-label" else attr)
        if v and _xq(v) and not (attr == "name" and is_dynamic(v)):
            c.append(("xpath", f"//{tag}[@{attr}={_xq(v)}]"))
    if g("xpath"):
        c.append(("xpath", info["xpath"]))                           # absolute path: last resort
    seen, out = set(), []                                           # de-dupe, keep order
    for s_, v_ in c:
        if (s_, v_) not in seen:
            seen.add((s_, v_))
            out.append((s_, v_))
    return out


def validate(page, strategy: str, value: str) -> int:
    """Number of matches on the live page (0 if invalid/hidden)."""
    try:
        loc = to_playwright(page, strategy, value)
        n = loc.count()
        if n >= 1 and not loc.first.is_visible():
            return 0
        return n
    except Exception:
        return 0


def identifying(strategy: str, value: str) -> bool:
    """Does this locator say WHICH element it is? Test ids, ids, accessible role + name, labels, placeholders and exact text do.
    A class list (input.w-full), a framework state attribute ([data-discover="true"]) or a position xpath (/html[1]/body[1]/...)
    is shared by many elements."""
    v = (value or "").strip()
    if strategy in ("testid", "id", "role", "label", "placeholder", "text", "name", "title", "alt"):
        return bool(v)
    if strategy == "css":
        if v.startswith("#"):
            return True
        m = re.fullmatch(r'\[([\w-]+)="([^"]+)"\]', v)
        return bool(m) and not is_state_attr(m.group(1), m.group(2))
    if strategy == "xpath":
        return "normalize-space" in v or "@id=" in v or "@data-test" in v
    return False


def _is_marked(page, strategy: str, value: str, mark: str) -> bool:
    """Is the one element this locator finds the element the tester actually used (it carries the attribute `mark`)?"""
    try:
        return to_playwright(page, strategy, value).first.get_attribute(mark, timeout=800) is not None
    except Exception:  # noqa: BLE001
        return False


def build_locators(page, info: dict, max_n: int = 3, mark: str = "") -> tuple[list[dict], str]:
    """Return up to `max_n` validated locators [{strategy,value,match_count}] and a confidence label.

    `mark` (recording / Object Spy): the attribute put on the element the tester used. A locator only counts when it finds
    THAT element. If the page has already moved on (a dialog covers the form, the next screen is loading) the locators that
    name the element (role, label, placeholder...) find nothing for a moment; they are then kept, unverified, in front of any
    class-only locator, which would otherwise be the only one left and point at some other box on the next run."""
    valid: list[dict] = []
    cands = candidates(info)
    for strategy, value in cands:
        n = validate(page, strategy, value)
        if n == 1 and (not mark or _is_marked(page, strategy, value, mark)):
            valid.append({"strategy": strategy, "value": value, "match_count": 1})
        if len(valid) >= max_n:
            break
    if mark and not any(identifying(l["strategy"], l["value"]) for l in valid):
        named = [{"strategy": s, "value": v, "match_count": 0} for s, v in cands if identifying(s, v)][:max_n]
        if named:
            return (named + valid)[:max_n], "Low"
    if not valid:
        # keep the structural fallback so the element is not lost, but mark it Low
        return [{"strategy": "xpath", "value": info["xpath"], "match_count": 0}], "Low"
    top = valid[0]["strategy"]
    conf = "High" if top in ("testid", "role", "label") else "Medium"
    return valid, conf


def collect(page) -> list[dict[str, Any]]:
    return page.evaluate(COLLECT_JS)


def scan_page(page, max_n: int = 10) -> list[dict[str, Any]]:
    """Collect elements and build locators (every type that works, up to `max_n`). Returns drafts ready to persist."""
    drafts, used_names = [], {}
    for info in collect(page):
        locs, conf = build_locators(page, info, max_n=max_n)
        name = element_name(info)
        used_names[name] = used_names.get(name, 0) + 1
        if used_names[name] > 1:
            name = f"{name} {used_names[name]}"
        drafts.append({"name": name, "type": element_type(info), "locators": locs, "confidence": conf,
                       "fingerprint": fingerprint(info), "box": info.get("box") or {}, "snippet": info.get("snippet", "")})
    return drafts


def open_page(page, url: str, timeout_ms: int = 45000) -> None:
    """Open a page and wait until it is usable. Single-page apps never reach 'networkidle', so that wait is optional."""
    page.goto(url, wait_until="load", timeout=timeout_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:  # noqa: BLE001
        pass
