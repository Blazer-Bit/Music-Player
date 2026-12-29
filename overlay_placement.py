"""Windows monitor work-area discovery and placement for any desktop widget."""

from __future__ import annotations

import ctypes
import math
import sys
from dataclasses import dataclass
from typing import Mapping, Sequence


LAYOUT_VERSION = 1
DEFAULT_SCALE = 1.0
MIN_SCALE = 0.75
MAX_SCALE = 1.5
DEFAULT_MARGIN = 24


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class MonitorWorkArea:
    name: str
    left: int
    top: int
    right: int
    bottom: int
    is_primary: bool = False

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


def enable_per_monitor_dpi_awareness() -> bool:
    """Keep Tk geometry and Windows monitor coordinates in physical pixels."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        return bool(user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
    except (AttributeError, OSError):
        return False


def window_dpi_scale(window_id: int, *, fallback_dpi: float = 96.0) -> float:
    """Convert 96-DPI logical sizes to this window's physical-pixel geometry."""
    dpi = fallback_dpi
    if sys.platform == 'win32':
        try:
            get_dpi = ctypes.windll.user32.GetDpiForWindow
            get_dpi.argtypes = [ctypes.c_void_p]
            get_dpi.restype = ctypes.c_uint
            dpi = get_dpi(window_id) or fallback_dpi
        except (AttributeError, OSError):
            pass
    try:
        dpi = float(dpi)
        return dpi / 96 if math.isfinite(dpi) and dpi > 0 else 1.0
    except (TypeError, ValueError, OverflowError):
        return 1.0


def monitor_work_areas() -> list[MonitorWorkArea]:
    """Return virtual-desktop work areas, including monitors left of primary."""
    if sys.platform != "win32":
        return []

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", ctypes.c_ulong),
            ("szDevice", ctypes.c_wchar * 32),
        ]

    monitors: list[MonitorWorkArea] = []
    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(RECT), ctypes.c_ssize_t)

    @callback_type
    def collect(handle, _hdc, _rect, _data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            work = info.rcWork
            monitors.append(MonitorWorkArea(
                info.szDevice, work.left, work.top, work.right, work.bottom,
                bool(info.dwFlags & 1),
            ))
        return 1

    user32.EnumDisplayMonitors(None, None, collect, 0)
    return monitors


def clamp_scale(value: object) -> float:
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SCALE
    if not math.isfinite(scale):
        return DEFAULT_SCALE
    return max(MIN_SCALE, min(MAX_SCALE, scale))


def clamp_rect(rect: Rect, work_area: MonitorWorkArea) -> Rect:
    maximum_x = max(work_area.left, work_area.right - rect.width)
    maximum_y = max(work_area.top, work_area.bottom - rect.height)
    return Rect(
        min(max(rect.x, work_area.left), maximum_x),
        min(max(rect.y, work_area.top), maximum_y),
        rect.width,
        rect.height,
    )


def _monitor_for_layout(layout: Mapping[str, object], monitors: Sequence[MonitorWorkArea]) -> MonitorWorkArea:
    if not monitors:
        raise ValueError("At least one monitor work area is required")
    requested = layout.get("monitor")
    if isinstance(requested, str):
        for monitor in monitors:
            if monitor.name.casefold() == requested.casefold():
                return monitor
    return next((monitor for monitor in monitors if monitor.is_primary), monitors[0])


def _ratio(value: object) -> float | None:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    return ratio if math.isfinite(ratio) and 0.0 <= ratio <= 1.0 else None


def _default_rect(work_area: MonitorWorkArea, width: int, height: int) -> Rect:
    return clamp_rect(Rect(work_area.right - width - DEFAULT_MARGIN, work_area.bottom - height - DEFAULT_MARGIN, width, height), work_area)


def monitor_for_rect(rect: Rect, monitors: Sequence[MonitorWorkArea]) -> MonitorWorkArea:
    """Choose the containing or nearest monitor, which also handles removal."""
    if not monitors:
        raise ValueError("At least one monitor work area is required")
    center_x = rect.x + rect.width // 2
    center_y = rect.y + rect.height // 2
    for monitor in monitors:
        if monitor.left <= center_x < monitor.right and monitor.top <= center_y < monitor.bottom:
            return monitor

    def distance_squared(monitor: MonitorWorkArea) -> int:
        nearest_x = min(max(center_x, monitor.left), monitor.right)
        nearest_y = min(max(center_y, monitor.top), monitor.bottom)
        return (center_x - nearest_x) ** 2 + (center_y - nearest_y) ** 2

    return min(monitors, key=distance_squared)


def save_layout(rect: Rect, work_area: MonitorWorkArea, *, scale: float) -> dict[str, object]:
    rect = clamp_rect(rect, work_area)
    available_width = max(1, work_area.width - rect.width)
    available_height = max(1, work_area.height - rect.height)
    return {
        "version": LAYOUT_VERSION,
        "monitor": work_area.name,
        "x_ratio": (rect.x - work_area.left) / available_width,
        "y_ratio": (rect.y - work_area.top) / available_height,
        "scale": clamp_scale(scale),
        "width": rect.width,
        "height": rect.height,
    }


def restore_rect(layout: Mapping[str, object] | None, monitors: Sequence[MonitorWorkArea], *, width: int, height: int) -> Rect:
    layout = layout or {}
    work_area = _monitor_for_layout(layout, monitors)
    x_ratio = _ratio(layout.get("x_ratio"))
    y_ratio = _ratio(layout.get("y_ratio"))
    if x_ratio is None or y_ratio is None:
        return _default_rect(work_area, width, height)
    available_width = max(0, work_area.width - width)
    available_height = max(0, work_area.height - height)
    return clamp_rect(Rect(
        work_area.left + round(x_ratio * available_width),
        work_area.top + round(y_ratio * available_height),
        width,
        height,
    ), work_area)


def center_rect(rect: Rect, layout: Mapping[str, object], monitors: Sequence[MonitorWorkArea]) -> Rect:
    """Center on the containing monitor, or the saved/primary recovery monitor."""
    monitor = monitor_for_rect(rect, monitors)
    center_x, center_y = rect.x + rect.width // 2, rect.y + rect.height // 2
    if not (monitor.left <= center_x < monitor.right and monitor.top <= center_y < monitor.bottom):
        anchor = restore_rect({**layout, 'x_ratio': .5, 'y_ratio': .5}, monitors, width=1, height=1)
        monitor = monitor_for_rect(anchor, monitors)
    return restore_rect({'monitor': monitor.name, 'x_ratio': .5, 'y_ratio': .5}, monitors,
                        width=min(rect.width, monitor.width), height=min(rect.height, monitor.height))
