"""Desktop widget settings and lifecycle, independent of Tk and playback.

Call from the GUI thread. Instance IDs are persistent configuration keys.
Settings getters return copies; updates merge rather than discard unknown keys.
Placement uses overlay_placement.save_layout/restore_rect directly.
"""

from __future__ import annotations

from copy import deepcopy
import logging
import math
from typing import Callable, Protocol

from overlay_placement import clamp_scale

WIDGET_SCHEMA_VERSION = 1
OVERLAY_ID = "desktop_overlay"
PLACEMENT_KEYS = ("version", "monitor", "x_ratio", "y_ratio", "width", "height")
COMMON_KEYS = ("scale", "opacity", "topmost", "locked")


class DesktopWidget(Protocol):
    def show(self) -> None: ...
    def hide(self) -> None: ...
    def close(self) -> None: ...


def _mapping(value: object) -> dict:
    return deepcopy(value) if isinstance(value, dict) else {}


def _number(value: object, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
        return max(low, min(high, number)) if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def normalize_settings(value: object, widget_type: str = "desktop_overlay") -> dict:
    result = _mapping(value)
    if not isinstance(result.get("type"), str) or not result["type"]:
        result["type"] = widget_type
    for key, default in (("visible", False), ("topmost", True), ("locked", False)):
        if not isinstance(result.get(key), bool):
            result[key] = default
    result["scale"] = clamp_scale(result.get("scale", 1.0))
    result["opacity"] = _number(result.get("opacity"), 1.0, 0.6, 1.0)
    placement = _mapping(result.get("placement"))
    placement.setdefault("version", 1)
    if not isinstance(placement.get("monitor"), str):
        placement["monitor"] = ""
    for key in ("x_ratio", "y_ratio"):
        placement[key] = _number(placement.get(key), -1.0, -1.0, 2.0)
        if not 0 <= placement[key] <= 1:
            placement[key] = None
    for key in ("width", "height"):
        value = placement.get(key)
        placement[key] = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
    result["placement"] = placement
    result["settings"] = _mapping(result.get("settings"))
    if result["type"] == "desktop_overlay":
        for key in ("waveform_visible", "lyrics_visible", "collapsed"):
            if key in result["settings"] and not isinstance(result["settings"][key], bool):
                result["settings"][key] = False
    return result


def overlay_record(layout: object, visible: object = False) -> dict:
    layout = _mapping(layout)
    record = {key: layout[key] for key in COMMON_KEYS if key in layout}
    record.update(type="desktop_overlay", visible=visible,
                  placement={key: layout[key] for key in PLACEMENT_KEYS if key in layout},
                  settings={key: value for key, value in layout.items()
                            if key not in COMMON_KEYS and key not in PLACEMENT_KEYS})
    return normalize_settings(record)


class WidgetManager:
    def __init__(self, config: dict, on_changed: Callable[[], None] | None = None) -> None:
        self._document = _mapping(config.get("widgets"))
        self._document.setdefault("version", WIDGET_SCHEMA_VERSION)
        self._records = _mapping(self._document.get("instances"))
        legacy = overlay_record(config.get("overlay_layout"), config.get("overlay_visible", False))
        if not isinstance(self._records.get(OVERLAY_ID), dict):
            self._records[OVERLAY_ID] = legacy
        else:
            current = self._records[OVERLAY_ID]
            for key in ("placement", "settings"):
                current[key] = {**legacy[key], **_mapping(current.get(key))}
            self._records[OVERLAY_ID] = {**legacy, **current}
        self._instances: dict[str, DesktopWidget] = {}
        self._on_changed = on_changed
        self._closed = False

    def get_settings(self, widget_id: str) -> dict:
        return normalize_settings(self._records.get(widget_id), widget_id)

    def update_settings(self, widget_id: str, changes: dict) -> None:
        if self._closed:
            return
        current = self.get_settings(widget_id)
        merged = {**current, **deepcopy(changes)}
        for key in ("placement", "settings"):
            if key in changes:
                merged[key] = {**current[key], **_mapping(changes[key])}
        updated = normalize_settings(merged, widget_id)
        if updated != self._records.get(widget_id):
            self._records[widget_id] = updated
            if self._on_changed:
                self._on_changed()

    def export_config(self) -> dict:
        document = deepcopy(self._document)
        document["instances"] = deepcopy(self._records)
        return document

    def overlay_layout(self) -> dict:
        record = self.get_settings(OVERLAY_ID)
        return {**record["settings"], **record["placement"],
                **{key: record[key] for key in COMMON_KEYS}}

    def update_overlay_layout(self, layout: dict) -> None:
        record = {key: layout[key] for key in COMMON_KEYS if key in layout}
        record["placement"] = {key: layout[key] for key in PLACEMENT_KEYS if key in layout}
        record["settings"] = {key: value for key, value in layout.items()
                              if key not in COMMON_KEYS and key not in PLACEMENT_KEYS}
        self.update_settings(OVERLAY_ID, record)

    def register(self, widget_id: str, widget: DesktopWidget, widget_type: str | None = None) -> None:
        if self._closed:
            raise RuntimeError("Widget manager is closed")
        if not widget_id or widget_id in self._instances:
            raise ValueError(f"Duplicate or empty widget ID: {widget_id!r}")
        self._instances[widget_id] = widget
        self.update_settings(widget_id, {"type": widget_type or self.get_settings(widget_id)["type"]})

    def get_widget(self, widget_id: str) -> DesktopWidget | None:
        return self._instances.get(widget_id)

    def show(self, widget_id: str) -> None:
        self._instances[widget_id].show()
        self.update_settings(widget_id, {"visible": True})

    def hide(self, widget_id: str) -> None:
        widget = self._instances.get(widget_id)
        if widget is not None:
            widget.hide()
        self.update_settings(widget_id, {"visible": False})

    def unregister(self, widget_id: str) -> None:
        """Destroy the live instance, retaining settings for later recreation."""
        widget = self._instances.pop(widget_id, None)
        if widget is not None:
            try:
                widget.close()
            finally:
                self.update_settings(widget_id, {"visible": False})

    def close(self) -> None:
        """Close all instances without changing their next-start visibility."""
        if self._closed:
            return
        self._closed = True
        instances, self._instances = self._instances, {}
        for widget_id, widget in instances.items():
            try:
                widget.close()
            except Exception:
                logging.exception("Could not close desktop widget %s", widget_id)
