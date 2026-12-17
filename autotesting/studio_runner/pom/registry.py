"""Immutable snapshot of the object repository, loaded once per run.

Ported near-verbatim from the PSW UI Test Studio project (studio_runner/pom/registry.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LocatorDef:
    strategy: str
    value: str


@dataclass(frozen=True)
class ElementDef:
    id: int
    name: str
    page_name: str
    type: str
    locators: tuple[LocatorDef, ...]
    params: tuple[str, ...] = ()

    @property
    def path(self) -> str:
        return f"{self.page_name} › {self.name}"


@dataclass(frozen=True)
class PageDef:
    id: int
    name: str
    url: str


@dataclass
class Registry:
    elements: dict[int, ElementDef] = field(default_factory=dict)
    pages: dict[int, PageDef] = field(default_factory=dict)

    def element(self, element_id: int) -> ElementDef:
        try:
            return self.elements[int(element_id)]
        except KeyError:
            raise KeyError(f"Element #{element_id} no longer exists in the repository") from None

    def page(self, page_id: int) -> PageDef:
        try:
            return self.pages[int(page_id)]
        except KeyError:
            raise KeyError(f"Page #{page_id} no longer exists in the repository") from None


def registry_to_dict(reg: Registry) -> dict:
    return {
        "pages": [{"id": p.id, "name": p.name, "url": p.url} for p in reg.pages.values()],
        "elements": [{"id": e.id, "name": e.name, "page_name": e.page_name, "type": e.type, "params": list(e.params),
                      "locators": [{"strategy": l.strategy, "value": l.value} for l in e.locators]}
                     for e in reg.elements.values()],
    }


def registry_from_dict(d: dict) -> Registry:
    reg = Registry()
    for p in d.get("pages", []):
        reg.pages[p["id"]] = PageDef(p["id"], p["name"], p["url"])
    for e in d.get("elements", []):
        reg.elements[e["id"]] = ElementDef(
            id=e["id"], name=e["name"], page_name=e["page_name"], type=e["type"],
            locators=tuple(LocatorDef(l["strategy"], l["value"]) for l in e["locators"]),
            params=tuple(e.get("params", [])))
    return reg
