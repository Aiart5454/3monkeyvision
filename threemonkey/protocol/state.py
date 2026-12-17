"""State contracts: snapshot / delta / elements (PROTOCOL.md 'State').

Bounds are physical pixels relative to the display origin; the native
adapter performs explicit DPI conversion before constructing these.
Secret/password field values are never part of state (no `value` key).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .base import ProtocolError


@dataclass(frozen=True)
class Bounds:
    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if self.x < 0 or self.y < 0:
            raise ProtocolError("bounds origin must be >= 0")
        if self.width <= 0 or self.height <= 0:
            raise ProtocolError("bounds width/height must be > 0")

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Bounds":
        try:
            return cls(int(raw["x"]), int(raw["y"]), int(raw["width"]), int(raw["height"]))
        except KeyError:
            raise ProtocolError(f"bounds missing fields: {raw!r}") from None
        except (TypeError, ValueError):
            raise ProtocolError(f"bounds has non-integer fields: {raw!r}") from None


@dataclass(frozen=True)
class Display:
    id: str
    width: int
    height: int
    scale: float
    origin_x: int
    origin_y: int

    def __post_init__(self) -> None:
        if not self.id:
            raise ProtocolError("display id must be non-empty")
        if self.width <= 0 or self.height <= 0:
            raise ProtocolError("display dimensions must be > 0")
        if self.scale <= 0:
            raise ProtocolError("display scale must be > 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "width": self.width,
            "height": self.height,
            "scale": self.scale,
            "origin": {"x": self.origin_x, "y": self.origin_y},
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Display":
        try:
            origin = raw["origin"]
            return cls(
                id=str(raw["id"]),
                width=int(raw["width"]),
                height=int(raw["height"]),
                scale=float(raw["scale"]),
                origin_x=int(origin["x"]),
                origin_y=int(origin["y"]),
            )
        except (KeyError, TypeError, ValueError):
            raise ProtocolError(f"invalid display: {raw!r}") from None


_ELEMENT_KEYS = {
    "id", "role", "label", "bounds", "display_id",
    "enabled", "visible", "focused", "confidence", "source", "uncertain",
}


@dataclass(frozen=True)
class Element:
    id: str
    role: str
    label: str
    bounds: Bounds
    display_id: str | None = None
    enabled: bool = True
    visible: bool = True
    focused: bool = False
    confidence: float = 1.0
    source: str = "unknown"  # accessibility | ocr | vision | mock
    uncertain: bool = False  # partial overlap / stale — not an action target

    def __post_init__(self) -> None:
        if not self.id:
            raise ProtocolError("element id must be non-empty")
        if not self.role:
            raise ProtocolError("element role must be non-empty")
        if not 0.0 <= self.confidence <= 1.0:
            raise ProtocolError("confidence must be within [0, 1]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "label": self.label,
            "bounds": self.bounds.to_dict(),
            "display_id": self.display_id,
            "enabled": self.enabled,
            "visible": self.visible,
            "focused": self.focused,
            "confidence": self.confidence,
            "source": self.source,
            "uncertain": self.uncertain,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Element":
        if not isinstance(raw, dict):
            raise ProtocolError("element must be a JSON object")
        # Password/secret values are never transmitted; reject them loudly.
        if "value" in raw:
            raise ProtocolError("element carries a value field — secrets must never enter state")
        unknown = set(raw) - _ELEMENT_KEYS
        if unknown:
            raise ProtocolError(f"element has unknown keys: {sorted(unknown)}")
        try:
            bounds = Bounds.from_dict(raw["bounds"])
        except KeyError:
            raise ProtocolError(f"element missing 'bounds': {raw!r}") from None
        return cls(
            id=str(raw["id"]),
            role=str(raw["role"]),
            label=str(raw.get("label", "")),
            bounds=bounds,
            display_id=raw.get("display_id"),
            enabled=bool(raw.get("enabled", True)),
            visible=bool(raw.get("visible", True)),
            focused=bool(raw.get("focused", False)),
            confidence=float(raw.get("confidence", 1.0)),
            source=str(raw.get("source", "unknown")),
            uncertain=bool(raw.get("uncertain", False)),
        )


@dataclass(frozen=True)
class StateSnapshot:
    revision: int
    displays: tuple[Display, ...]
    active_window: str | None  # None = explicitly unknown, never fabricated
    elements: tuple[Element, ...]
    capture_timestamp: float

    def __post_init__(self) -> None:
        if self.revision < 0:
            raise ProtocolError("revision must be >= 0")
        ids = [e.id for e in self.elements]
        if len(ids) != len(set(ids)):
            raise ProtocolError("duplicate element ids in snapshot")

    def elements_by_id(self) -> dict[str, Element]:
        return {e.id: e for e in self.elements}

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "displays": [d.to_dict() for d in self.displays],
            "active_window": self.active_window,
            "elements": [e.to_dict() for e in self.elements],
            "capture_timestamp": self.capture_timestamp,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StateSnapshot":
        try:
            return cls(
                revision=int(raw["revision"]),
                displays=tuple(Display.from_dict(d) for d in raw.get("displays", [])),
                active_window=raw.get("active_window"),
                elements=tuple(Element.from_dict(e) for e in raw.get("elements", [])),
                capture_timestamp=float(raw.get("capture_timestamp", 0.0)),
            )
        except KeyError:
            raise ProtocolError(f"snapshot missing required fields: {raw!r}") from None


@dataclass(frozen=True)
class StateDelta:
    base_revision: int
    revision: int
    added: tuple[Element, ...] = ()
    updated: tuple[Element, ...] = ()
    removed: tuple[str, ...] = ()  # element ids

    def __post_init__(self) -> None:
        if self.revision <= self.base_revision:
            raise ProtocolError("delta revision must be greater than base_revision")
        added_ids = {e.id for e in self.added}
        updated_ids = {e.id for e in self.updated}
        overlap = added_ids & updated_ids
        if overlap:
            raise ProtocolError(f"delta: ids in both added and updated: {sorted(overlap)}")
        clash = (added_ids | updated_ids) & set(self.removed)
        if clash:
            raise ProtocolError(f"delta: id in both touched and removed: {sorted(clash)}")
        if len(added_ids) != len(self.added) or len(updated_ids) != len(self.updated):
            raise ProtocolError("delta: duplicate ids within added/updated")