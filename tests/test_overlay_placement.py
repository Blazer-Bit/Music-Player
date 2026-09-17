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
