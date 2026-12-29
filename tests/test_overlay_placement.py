import unittest

from overlay_placement import (
    DEFAULT_SCALE,
    MonitorWorkArea,
    Rect,
    clamp_rect,
    restore_rect,
    save_layout,
)


PRIMARY = MonitorWorkArea("PRIMARY", 0, 0, 1920, 1040, is_primary=True)
LEFT = MonitorWorkArea("LEFT", -1280, 0, 0, 1024)


class OverlayPlacementTests(unittest.TestCase):
    def test_center_rect_reuses_current_or_saved_monitor_and_clamps_size(self):
        from overlay_placement import center_rect
        self.assertEqual(center_rect(Rect(-1200, 100, 300, 200), {}, [PRIMARY, LEFT]), Rect(-790, 412, 300, 200))
        self.assertEqual(center_rect(Rect(-5000, -5000, 300, 200), {'monitor': 'REMOVED'}, [PRIMARY, LEFT]), Rect(810, 420, 300, 200))
        self.assertEqual(center_rect(Rect(-5000, -5000, 2000, 1500), {'monitor': 'LEFT'}, [PRIMARY, LEFT]), Rect(-1280, 0, 1280, 1024))

    def test_window_dpi_scale_uses_windows_dpi_and_falls_back_on_invalid_handle(self):
        from unittest.mock import Mock, patch
        import overlay_placement
        api = Mock(return_value=144)
        with patch.object(overlay_placement.sys, 'platform', 'win32'), patch.object(overlay_placement.ctypes, 'windll', create=True) as libraries:
            libraries.user32.GetDpiForWindow = api
            self.assertEqual(overlay_placement.window_dpi_scale(123), 1.5)
            api.return_value = 0
            self.assertEqual(overlay_placement.window_dpi_scale(123, fallback_dpi=192), 2)

    def test_window_dpi_scale_invalid_fallback_is_safe(self):
        from unittest.mock import patch
        import overlay_placement
        with patch.object(overlay_placement.sys, 'platform', 'other'):
            for value in ('bad', float('nan'), float('inf'), 0, -10):
                self.assertEqual(overlay_placement.window_dpi_scale(123, fallback_dpi=value), 1)

    def test_clamp_rect_keeps_entire_overlay_in_negative_coordinate_monitor(self):
        rect = clamp_rect(Rect(-1400, 1000, 332, 96), LEFT)

        self.assertEqual(rect, Rect(-1280, 928, 332, 96))

    def test_save_and_restore_preserves_relative_position_on_resolution_change(self):
        layout = save_layout(Rect(794, 432, 332, 96), PRIMARY, scale=DEFAULT_SCALE)
        resized = MonitorWorkArea("PRIMARY", 0, 0, 2560, 1400, is_primary=True)

        restored = restore_rect(layout, [resized], width=332, height=96)

        self.assertEqual(restored, Rect(1114, 597, 332, 96))

    def test_restore_uses_primary_monitor_when_saved_monitor_is_disconnected(self):
        layout = {
            "version": 1,
            "monitor": "LEFT",
            "x_ratio": 0.5,
            "y_ratio": 0.5,
            "scale": 1.0,
        }

        restored = restore_rect(layout, [PRIMARY], width=332, height=96)

        self.assertEqual(restored, Rect(794, 472, 332, 96))

    def test_restore_repairs_invalid_saved_values_and_defaults_to_corner(self):
        restored = restore_rect({"version": 1, "monitor": "UNKNOWN", "x_ratio": "bad", "scale": 99}, [PRIMARY], width=332, height=96)

        self.assertEqual(restored, Rect(1564, 920, 332, 96))


if __name__ == "__main__":
    unittest.main()
